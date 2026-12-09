"""The plan stage (00 section 2 stage 1; 09 sections 4-5; 02 sections 3, 6; 12 section 7).

    manifest -> validate -> index (read and scope-checked, or built) -> query -> filters ->
    role assets -> freeze -> budget gate -> plan-time checks against real granules ->
    vintage check -> work lists -> plan.json + report.md

Everything that can fail cheaply fails here, before a worker exists. Nothing here reads a pixel
band: the data-dependent checks open headers, `variables()` and embedded class tables only.
The budget gate (09 section 4) sits BEFORE those checks: against a catalogue source they
download real assets, and an over-budget plan must refuse before the first byte.
"""
from __future__ import annotations

import dataclasses
import hashlib
import logging
import os
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pandas as pd
import rasterio
import yaml
from rasterio.warp import transform_bounds

from stratum import console
from stratum.access import (
    AssetStore,
    AssetStoreError,
    CachedAsset,
    CMRSource,
    LocalSource,
    RangedAsset,
    RangeUnsupported,
    asset_cache_for,
    is_local,
    local_path,
    reader_for,
    to_uri,
)
from stratum.access.store import asset_sizes
from stratum.ancillary import AuxSource, aux_key_for, file_digest, warp_aux_tile
from stratum.cache import CacheRoot
from stratum.classes import Enumeration, EnumerationError, Remap, identity_enumeration
from stratum.filters import FilterError, FilterReport, apply_filters, build_filters
from stratum.index import (
    INDEX_FILE,
    build_index,
    freeze_index,
    granule_refs,
    index_scope_record,
    merge_index,
    query_index,
    read_index,
    read_index_scope,
    read_index_table,
    role_asset,
    role_uri,
    scope_problems,
    write_index,
)
from stratum.manifest import Manifest, load_manifest, manifest_hash, validate_static
from stratum.plan.document import (
    MERGED_NAME,
    PLAN_SCHEMA_VERSION,
    REPORT_NAME,
    STAGES,
    PlanError,
    context_to_doc,
    epoch_to_doc,
    iso,
    period_to_doc,
    write_plan,
    write_work,
)
from stratum.plan.estimate import (
    DEFAULT_LAMBDA_MEMORY_MB,
    bbox_overlap,
    dtype_bytes,
    estimate,
    fmt_bytes,
    fmt_hours,
    layer_bytes_per_cell,
)
from stratum.plugins import resolve
from stratum.publish import build_mappers, check_formats
from stratum.reduce import validate_schema
from stratum.regrid import (
    REGRID_ALGO_VERSION,
    LatticeMismatch,
    lattice_offset,
    resolve_max_distance,
)
from stratum.resolve import (
    AliasBinding,
    ClassTableProbe,
    PlanContext,
    PluginBinding,
    RoleBinding,
    candidates,
    plugin_version,
    scorer_capability,
    scorer_outputs,
)
from stratum.resolve.observation import is_lonlat
from stratum.storage import Workspace
from stratum.types import (
    BUILTIN_SOURCES,
    AssetHandle,
    BandSpec,
    BlockRef,
    ClassTable,
    Epoch,
    GranuleReader,
    GranuleRef,
    GranuleSource,
    LayerSpec,
    SnapshotSchema,
    TileExtent,
    TileRef,
    VarSpec,
    scorer_output,
)

log = logging.getLogger(__name__)

Bbox = tuple[float, float, float, float]
#: Threads the planner stages class-table assets with (12 section 7).
PLAN_FETCH_WORKERS = 8


@dataclass
class PlanResult:
    """What `plan_run` produced. `over_budget` is reported, not raised: `stratum plan` exits 2
    on it and a run refuses unless `budget.on_exceed` is `warn` (09 section 4)."""

    run_id: str
    run_dir: Path
    root: Path
    document: dict[str, Any]
    report: str
    over_budget: bool
    budget_problems: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def on_exceed(self) -> str:
        return str(self.document["budget"]["on_exceed"])

    @property
    def refused(self) -> bool:
        """True when a run must not proceed: over budget and not `warn`."""
        return self.over_budget and self.on_exceed != "warn"


# ------------------------------------------------------------------------------------------ paths
def is_uri(text: str) -> bool:
    scheme = urlparse(text).scheme
    return len(scheme) > 1 and scheme.lower() != "file"


def resolve_local(m: Manifest, value: str, what: str) -> Path:
    """A manifest path made absolute against the manifest's directory. A remote URI is
    refused: storage beyond the local root is 12 section 4 / 08 section 1."""
    if is_uri(value):
        raise NotImplementedError(f"{what} {value!r} is a remote URI; this slice runs on a local "
                                  "root only (12 section 4, 08 section 1)")
    path = Path(value.removeprefix("file://")).expanduser()
    return path if path.is_absolute() else (m.base_dir / path).resolve()


def workspace_for(m: Manifest) -> Workspace:
    """`outputs.bucket` as a `Workspace`: cache/, runs/ and products/ hang off it, whether it is
    a directory or an `s3://` prefix. A bucket root gets a node-local mirror and the stages see
    a path either way (`stratum.storage`)."""
    return Workspace.for_root(m.outputs.bucket, base_dir=m.base_dir)


def storage_root(m: Manifest) -> Path:
    """Where this process reads and writes the root: the directory itself, or its mirror."""
    return workspace_for(m).path


# ------------------------------------------------------------------------------------------ index
def source_patterns(m: Manifest) -> dict[str, Mapping[str, Any]]:
    """`inputs.source.patterns` as a source takes it, `{collection: {asset: glob}}` for every
    kind (12 section 5). The one-glob form, `pattern:`, names no collection or asset, so it is
    accepted only when every role reads ONE collection and agrees on its asset: it becomes
    `{collection: {asset: pattern}}`, the asset named as the roles name it (or after the
    collection when none does)."""
    src = m.inputs.source
    assert src is not None
    if src.patterns:
        return dict(src.patterns)
    if src.pattern is None:
        raise PlanError(f"inputs.source (kind: {src.kind}) declares no patterns: "
                        "{collection: {asset: glob}}; nothing would be indexed (12 section 5)")
    collections = sorted({r.collection for r in m.inputs.roles.values()})
    assets = sorted({r.asset for r in m.inputs.roles.values() if r.asset})
    if len(collections) != 1 or len(assets) > 1:
        raise PlanError(f"inputs.source.pattern is one glob but the roles read collections "
                        f"{collections} / assets {assets}; use patterns: {{collection: {{asset: "
                        "glob}}} (12 section 5)")
    return {collections[0]: {assets[0] if assets else collections[0]: src.pattern}}


local_patterns = source_patterns   # the first-slice name


def pin_role_versions(m: Manifest, patterns: Mapping[str, Mapping[str, Any]],
                      ) -> dict[str, Mapping[str, Any]]:
    """Fold a role's `version:` into the collection's patterns entry (the long form, 12 section
    5) so a catalogue search is filtered on it and an unpinned one is not. Two roles pinning
    different versions of one collection, or a pin disagreeing with the long form, is a plan-time
    error (02 section 5)."""
    out: dict[str, Mapping[str, Any]] = {}
    pins: dict[str, set[str]] = {}
    for role in m.inputs.roles.values():
        if role.version:
            pins.setdefault(role.collection, set()).add(str(role.version))
    for collection, versions in pins.items():
        if len(versions) > 1:
            raise PlanError(f"roles pin {collection} to versions {sorted(versions)}; a collection "
                            "resolves to one version per run (02 section 5)")
    for collection, spec in patterns.items():
        pinned = next(iter(pins.get(collection, ())), None)
        long_form = "assets" in spec and isinstance(spec["assets"], Mapping)
        if pinned is None:
            out[collection] = spec
        elif long_form:
            declared = spec.get("version")
            if declared is not None and str(declared) != pinned:
                raise PlanError(f"inputs.source.patterns.{collection} pins version {declared!r} "
                                f"but a role pins {pinned!r} (02 section 5)")
            out[collection] = {**spec, "version": pinned}
        else:
            out[collection] = {"version": pinned, "assets": dict(spec)}
    return out


def source_from_manifest(m: Manifest) -> GranuleSource:
    """`inputs.source` as a `GranuleSource`, dispatching on `kind` (12 section 5-6): `local`
    walks `root`; `cmr` searches with `patterns` (role `version:` pins folded in) over
    `provider`, https URLs only - `prefer: direct` is refused naming 12 section 4; `stac` and
    `parquet` are later slices."""
    src = m.inputs.source
    if src is None:
        raise PlanError("inputs.source is not set; nothing to build the index from "
                        "(12 section 6)")
    if src.kind == "local":
        assert src.root is not None
        return LocalSource(resolve_local(m, src.root, "inputs.source.root"), source_patterns(m))
    if src.kind == "cmr":
        if src.prefer == "direct":
            raise NotImplementedError("inputs.source.prefer: direct - s3:// access is in-region "
                                      "only and a later slice; use prefer: https (12 section 4)")
        return CMRSource(pin_role_versions(m, source_patterns(m)),
                         provider=src.provider or "LPCLOUD", prefer=src.prefer or "https")
    raise NotImplementedError(f"inputs.source.kind: {src.kind} is a later slice (12 section 5)")


def local_source(m: Manifest) -> LocalSource:
    """The first-slice entry point: `source_from_manifest` for a `local` source only."""
    src = m.inputs.source
    if src is None or src.kind != "local":
        raise PlanError("inputs.source is not a local source; build the index with "
                        "`stratum index build` from a catalogue source (12 section 5)")
    source = source_from_manifest(m)
    assert isinstance(source, LocalSource)
    return source


def index_scope(m: Manifest, source: GranuleSource) -> dict[str, Any]:
    """What an index build asks the source for. A catalogue source is scoped to the manifest's
    AOI bbox and time range - the query is cheap and the answer is frozen per run - while a
    local source indexes its whole directory (12 section 5)."""
    if isinstance(source, LocalSource):
        return {}
    return {"bbox": m.aoi_bbox(), "start": m.time.start, "end": m.time.end}


def build_index_from_manifest(m: Manifest, *, collections: Sequence[str] | None = None,
                              since: datetime | None = None, path: Path | None = None) -> Path:
    """`stratum index build`: populate `inputs.index_location` from `inputs.source` - a local
    directory, or CMR over the manifest's AOI and time range (`index_scope`) - and record that
    scope in the file so `plan_run` can refuse a manifest the index does not cover (02 section
    6). `plan_run` calls this implicitly when the index file is absent, so a run is one command.

    `since` is a refresh, not a rebuild: it reaches the source as `updated_since` (revision
    date, or file mtime) and the rows that come back REPLACE their earlier versions in the
    existing index, keyed on (collection, collection_version, granule_id); every other row is
    kept, and the scope stays the one the index was built with (12 section 5). A refresh needs
    an existing index whose scope covers the manifest - a wider manifest is a full rebuild."""
    source = source_from_manifest(m)
    wanted = list(collections) if collections else list(getattr(source, "collections", ()))
    scope_kw = index_scope(m, source)
    target = path if path is not None else index_path(m)
    src = m.inputs.source
    assert src is not None
    existing = None
    if since is not None:
        if not target.is_file():
            raise PlanError(f"--since refreshes an existing index, and {target} does not exist; "
                            "build it first without --since (12 section 5)")
        scope = read_index_scope(target)
        problems = scope_problems(scope, source=src.kind, collections=wanted, **scope_kw)
        if problems:
            raise PlanError(f"--since cannot widen an index; {target} does not cover this "
                            "manifest (rebuild it without --since):\n  - "
                            + "\n  - ".join(problems))
        existing = read_index_table(target)
    else:
        scope = index_scope_record(source=src.kind, provider=src.provider, collections=wanted,
                                   **scope_kw)
    table = build_index(source, collections=wanted, updated_since=since, **scope_kw)
    skipped = getattr(source, "skipped", None)
    if skipped:
        log.warning("index build skipped records with no primary file: %s", dict(skipped))
    if existing is not None:
        log.info("index refresh: %d revised row(s) merged into %d", table.num_rows,
                 existing.num_rows)
        table = merge_index(existing, table)
    return write_index(table, target, scope)


def check_index_scope(m: Manifest, idx_path: Path, collections: Sequence[str]) -> None:
    """A run reads whatever index `inputs.index_location` holds, so before planning against it
    the planner checks that the index was built for at least this manifest: same source kind,
    every collection the roles read, an AOI bbox and `[time.start, time.end)` inside the ones
    indexed (02 section 6; 12 section 5). Widening `time.end` after the build would otherwise
    plan silently against the narrower index. Refuses with the reasons and the fix."""
    src = m.inputs.source
    problems = scope_problems(read_index_scope(idx_path), source=src.kind if src else None,
                              collections=collections, bbox=m.aoi_bbox(),
                              start=m.time.start, end=m.time.end)
    if problems:
        raise PlanError(f"index {idx_path} does not cover this manifest:\n  - "
                        + "\n  - ".join(problems)
                        + "\nRebuild it with `stratum index build -m <manifest>` (or delete it "
                        "and let `stratum plan` build it) (02 section 6, 12 section 5)")


def index_path(m: Manifest) -> Path:
    """`inputs.index_location` is a directory; the index file inside has a fixed name
    (INDEX_FILE), so nobody names or renames it by hand (12 section 6)."""
    if m.inputs.index_location is None:
        raise PlanError("inputs.index_location is not set; a run reads a frozen index "
                        "(02 section 6)")
    return resolve_local(m, m.inputs.index_location, "inputs.index_location") / INDEX_FILE


def pin_versions(m: Manifest, frame: pd.DataFrame) -> pd.DataFrame:
    """A collection the index holds under several `collection_version`s must be pinned with
    `version:` on every role that reads it (02 section 5, 12 section 3); pinned versions drop
    the other rows."""
    keep = pd.Series(True, index=frame.index)
    for name, role in m.inputs.roles.items():
        rows = frame["collection"] == role.collection
        versions = sorted(set(frame.loc[rows, "collection_version"].astype(str)))
        if role.version is not None:
            if str(role.version) not in versions and versions:
                raise PlanError(f"inputs.roles.{name}: version {role.version!r} pinned but the "
                                f"index holds {role.collection} only as {versions}")
            keep &= ~rows | (frame["collection_version"].astype(str) == str(role.version))
        elif len(versions) > 1:
            raise PlanError(f"inputs.roles.{name}: the index holds {role.collection} under "
                            f"collection versions {versions}; pin one with version: "
                            "(02 section 5)")
    return frame[keep].reset_index(drop=True)


# ---------------------------------------------------------------------------------------- plugins
def instantiate(kind: str, ref: str, params: Mapping[str, Any]) -> PluginBinding:
    inst = resolve(kind, ref)(**dict(params))
    return PluginBinding(ref=ref, version=plugin_version(inst), params=dict(params), instance=inst)


def role_of(m: Manifest, name: str) -> str:
    if name in m.inputs.roles:
        return name
    return m.inputs.band_aliases[name].role


def roles_needed(m: Manifest, scorer: PluginBinding, masks: Sequence[PluginBinding],
                 geolocation_role: str) -> list[str]:
    """The roles a granule must provide to contribute: everything resolve reads (schema
    sources, scorer and mask `required_roles`, through aliases) plus the geolocation role regrid
    reads `loc` from. Manifest order."""
    wanted = {role_of(m, layer.source) for layer in m.snapshot.layers.values()
              if layer.source not in BUILTIN_SOURCES and scorer_output(layer.source) is None}
    wanted.update(role_of(m, r) for r in scorer.instance.required_roles)
    for mk in masks:
        wanted.update(role_of(m, r) for r in getattr(mk.instance, "required_roles", ()))
    wanted.add(geolocation_role)
    return [r for r in m.inputs.roles if r in wanted]


# ------------------------------------------------------------------------------------ inspection
@dataclass
class Inspection:
    """What the planner learned from real granules (12 section 7, 13 section 3)."""

    schema: SnapshotSchema
    aliases: dict[str, AliasBinding]
    band_counts: dict[str, int]
    remaps: dict[str, dict[str, Remap]]
    class_tables: dict[str, dict[str, list[str]]]     # layer -> fingerprint -> granule ids
    sensor_shape: tuple[int, ...]
    # layer -> {identity, groups: [{identity, sampled, fingerprint, granules}]}, for a layer
    # whose role declares `class_table.identity`; absent when every granule was read
    table_sampling: dict[str, dict[str, Any]] = field(default_factory=dict)
    staged: list[dict[str, Any]] = field(default_factory=list)   # remote assets fetched at plan
    # role -> the VarSpec the sample granule reported; what a `stack` resolve keeps per cell is
    # priced from these (08 section 2)
    specs: dict[str, VarSpec] = field(default_factory=dict)
    ranged: list[dict[str, Any]] = field(default_factory=list)   # ...and those only range-read


class _Opener:
    """One open reader context per asset URI, closed together. Every open goes through the
    store with the asset's catalogue checksum, so a remote asset is staged into the node-local
    asset cache exactly as a worker would stage it (12 section 4) and is a cache hit for the
    run; `staged` records each remote asset the planner touched, for the report."""

    def __init__(self, store: AssetStore, readers: Mapping[str, GranuleReader]) -> None:
        self.store, self.readers = store, readers
        self.contexts: dict[str, Any] = {}
        self.staged: list[dict[str, Any]] = []
        #: remote assets read over byte ranges and never staged (12 section 4)
        self.ranged: list[dict[str, Any]] = []
        self._seen: set[str] = set()

    def open(self, collection: str, uri: str, checksum: str | None = None
             ) -> tuple[GranuleReader, Any]:
        if uri in self.contexts:
            return self.readers[collection], self.contexts[uri]
        return self.open_handle(collection, uri, self.store.open(uri, checksum=checksum))

    def open_handle(self, collection: str, uri: str, handle: AssetHandle
                    ) -> tuple[GranuleReader, Any]:
        """`open` with the handle already obtained - staged, or a warmed `RangedAsset`."""
        reader = self.readers[collection]
        ctx = self.contexts.get(uri)
        if ctx is None:
            if uri not in self._seen and isinstance(handle, CachedAsset | RangedAsset):
                self._seen.add(uri)
                if isinstance(handle, RangedAsset):
                    self.ranged.append({"uri": uri, "requests": handle.requests,
                                        "bytes": handle.bytes, "size": handle.size})
                else:
                    path = handle.path()
                    self.staged.append({"uri": uri, "path": str(path),
                                        "bytes": path.stat().st_size if path else 0})
            ctx = self.contexts[uri] = reader.open(handle)
        return reader, ctx

    def close(self) -> None:
        for ctx in self.contexts.values():
            close = getattr(ctx, "close", None)
            if close is not None:
                close()
        self.contexts.clear()


def _resolve_alias(name: str, spec_alias: Any, var: VarSpec | None) -> AliasBinding:
    if var is None:
        raise PlanError(f"inputs.band_aliases.{name}: role {spec_alias.role!r} could not be "
                        "inspected on any granule")
    if len(var.shape) < 3:
        raise PlanError(f"inputs.band_aliases.{name}: role {spec_alias.role!r} variable "
                        f"{var.name!r} is single-band {var.shape}; an alias needs a band axis")
    nbands = int(var.shape[2])
    if spec_alias.band is not None:
        if not 0 <= spec_alias.band < nbands:
            raise PlanError(f"inputs.band_aliases.{name}: band {spec_alias.band} is outside "
                            f"{var.name!r}'s {nbands} bands (0-based)")
        return AliasBinding(spec_alias.role, int(spec_alias.band))
    hits: set[int] | None = None
    for attr, wanted in spec_alias.match.items():
        values = var.band_attrs.get(attr)
        if values is None:
            raise PlanError(f"inputs.band_aliases.{name}: reader reports no band attribute "
                            f"{attr!r} for {var.name!r}; it has {sorted(var.band_attrs)}")
        found = {i for i, v in enumerate(values) if _matches(v, wanted, spec_alias.tolerance)}
        hits = found if hits is None else hits & found
    if not hits or len(hits) != 1:
        raise PlanError(f"inputs.band_aliases.{name}: match {spec_alias.match} selects "
                        f"{sorted(hits or ())} bands of {var.name!r}; exactly one is required "
                        "(11 section 5)")
    return AliasBinding(spec_alias.role, hits.pop())


def _matches(value: Any, wanted: Any, tolerance: float | None) -> bool:
    if tolerance is not None:
        try:
            return abs(float(value) - float(wanted)) <= tolerance
        except (TypeError, ValueError):
            return False
    return value == wanted or str(value).strip() == str(wanted).strip()


#: How many aux parts a plan identifies at once (`declare_aux`). Few on purpose: these are
#: requests to someone else's server, and sixteen at once were refused.
AUX_PROBE_THREADS = 4


def _aux_part(store: AssetStore, uri: str) -> tuple[str, str | None]:
    """One part of an aux source as `(identity, etag)`, the identity being what enters the key.

    A local file is hashed: it is here, and its content is the only identity it has. A remote
    one is asked for its ETag and size in a one-byte request and NOT downloaded - a plan decides
    what a run would do, and a CONUS land-cover source is 157 files and 10 GB. An ETag changes
    whenever the object is replaced, which is the property the key needs (06 section 3, rule 4).
    A server that reports no ETag leaves nothing to key on but the bytes, so that part alone is
    staged and hashed, with a warning.
    """
    if is_local(uri):
        return file_digest(local_path(uri)), None
    etag, size = store.probe(uri)
    if etag is None:
        log.warning("aux %s reports no ETag; staging it at plan time to hash it", uri)
        path = store.open(uri).path()
        if path is None:
            raise AssetStoreError(f"{uri} did not stage to a local file")
        return file_digest(Path(path)), None
    return f"etag:{etag}:{size if size is not None else '?'}", etag


def _aux_identity(parts: Sequence[str]) -> str:
    """The identity of a source that is several parts: the digest of the parts' identities, in
    the order declared, so reordering a mosaic is a different artifact (later parts win). The
    same formula as `sources_digest`, so an all-local source keeps the key it always had."""
    if len(parts) == 1:
        return parts[0]
    return "sha256:" + hashlib.sha256("\n".join(parts).encode()).hexdigest()


def _aux_file_problem(path: Path, spec: Any) -> str | None:
    """Why a local aux file cannot be put on the grid as declared, or None. `spec` is the
    manifest's `AuxSpec` or the plan's `AuxSource`: both say `kind` and, for a vector, `burn`."""
    if spec.kind == "vector":
        from stratum.ancillary.vector import vector_problem

        return vector_problem(path, getattr(spec, "burn", None))
    with rasterio.open(str(path)) as src:
        if src.crs is None:
            return "has no CRS, so it cannot be warped onto the grid (05 section 2)"
    return None


def declare_aux(m: Manifest, store: AssetStore, manifest_dir: Path | None = None
                ) -> dict[str, AuxSource]:
    """Resolve every declared aux source to an identity, without fetching a remote one
    (05 section 5).

    What declaration buys at plan time:

    1. A typo in a DEM path or URL fails here, before compute is provisioned - not in 4,000
       concurrent workers. A local file is opened and must carry a CRS; a remote one must answer.
    2. The source's identity enters the cache key, so replacing a file in place under a stable
       URI invalidates correctly (06 section 3, rule 4).

    What it no longer does is download and warp. A plan, and so a dry run, costs one small
    request per remote part; the bytes are staged and the tiles warped by the run, before its
    first stage (`stage_aux`, `warp_aux_for_tiles`).
    """
    sources: dict[str, AuxSource] = {}
    problems: list[str] = []

    def part(alias: str, uri: str) -> tuple[str, str, str | None] | str:
        """`(full uri, identity, etag)`, or the problem as a string."""
        try:
            if "://" not in uri or uri.startswith("file://"):
                bare = uri.removeprefix("file://")
                local = (manifest_dir / bare) if manifest_dir is not None \
                    else resolve_local(m, bare, f"aux.{alias}.uri")
                full = to_uri(Path(local).resolve())
                problem = _aux_file_problem(local_path(full), m.aux[alias])
                if problem:
                    return f"aux.{alias}: {uri} {problem}"
            else:
                full = uri
            identity, etag = _aux_part(store, full)
            return full, identity, etag
        except (AssetStoreError, OSError, rasterio.errors.RasterioIOError) as e:
            return f"aux.{alias}: {uri} could not be read: {e}"

    for alias, spec in m.aux.items():
        uris: list[str] = []
        parts: list[str] = []
        etags: list[str] = []
        # one small request per remote part, so a source of many parts is asked concurrently;
        # `map` keeps the declared order, which the identity depends on
        with ThreadPoolExecutor(max_workers=min(AUX_PROBE_THREADS, len(spec.uris))) as pool:
            answers = list(pool.map(lambda u, a=alias: part(a, u), spec.uris))
        for answer in answers:
            if isinstance(answer, str):
                problems.append(answer)
                continue
            full, identity, etag = answer
            uris.append(full)
            parts.append(identity)
            if etag:
                etags.append(etag)
        if uris and len(uris) == len(spec.uris):
            every_local = all(is_local(u) for u in uris)
            sources[alias] = AuxSource(
                alias=alias,
                uri=spec.uris[0] if len(uris) == 1 else f"{spec.uris[0]} (+{len(uris) - 1})",
                paths=tuple(local_path(u) for u in uris) if every_local else (),
                digest=_aux_identity(parts), kind=spec.kind,
                resampling=str(spec.resampling), etag=",".join(etags) or None,
                uris=tuple(uris), burn=getattr(spec, "burn", None),
                all_touched=getattr(spec, "all_touched", None))
    if problems:
        raise PlanError("aux sources are not usable (05 section 5):\n  - "
                        + "\n  - ".join(problems))
    return sources


def stage_aux(source: AuxSource, store: AssetStore) -> AuxSource:
    """`source` with every part on local disk, ready to warp. A source that is already local is
    returned as it is.

    The parts are identified again as they are staged, and the run stops if the identity is no
    longer the one the plan keyed on: a file replaced between plan and run would otherwise be
    warped under a key that names its predecessor.
    """
    if source.paths:
        return source
    paths: list[Path] = []
    parts: list[str] = []
    for uri in source.uris:
        identity, _ = _aux_part(store, uri)
        parts.append(identity)
        path = store.open(uri).path()
        if path is None:
            raise AssetStoreError(f"{uri} did not stage to a local file")
        problem = _aux_file_problem(Path(path), source)
        if problem:
            raise PlanError(f"aux.{source.alias}: {uri} {problem}")
        paths.append(Path(path))
    if _aux_identity(parts) != source.digest:
        raise PlanError(f"aux.{source.alias}: the source is not the one this run was planned "
                        f"against (identity {_aux_identity(parts)}, planned {source.digest}); "
                        "plan again")
    return dataclasses.replace(source, paths=tuple(paths))


def warp_aux_for_tiles(cache: CacheRoot, tiles: Sequence[TileRef],
                       sources: Mapping[str, AuxSource], pad: int = 0, *,
                       store: AssetStore | None = None, workers: int | None = None) -> int:
    """Warp every source in `sources` onto every tile in `tiles` that lacks it, before the
    first stage of a run. Returns how many warps were made.

    Done by whoever orchestrates the run, not by a worker and not by the plan (05 section 5).
    Not a worker: the asset cache is node-local, so a worker that fetched aux itself would pull
    the source once per invocation, while the artifact cache is shared - warped here, no worker
    ever opens the source. Not the plan: a plan decides, and warping a continent decides nothing.

    `tiles` is the tiles the run resolves, not the area of interest: a tile no granule reaches
    is never read. A source is staged only if some tile still needs it, so a run whose warps are
    all cached downloads nothing. Warps run in threads - GDAL releases the GIL - `workers` wide.
    """
    todo = [(tile, alias) for tile in tiles for alias, source in sources.items()
            if not cache.committed(aux_key_for(cache, tile, source, pad))]
    if not todo:
        return 0
    needed = sorted({alias for _, alias in todo})
    if any(not sources[a].paths for a in needed) and store is None:
        raise PlanError(f"aux source(s) {needed} need staging and no asset store was given")
    staged = {a: sources[a] if sources[a].paths else stage_aux(sources[a], store)
              for a in needed}
    width = max(1, min(workers or (os.cpu_count() or 1), len(todo)))
    with (ThreadPoolExecutor(max_workers=width) as pool,
          console.progress("aux", len(todo), lines=True) as advance):
        futures = [pool.submit(warp_aux_tile, cache, tile, staged[alias], pad)
                   for tile, alias in todo]
        for fut in as_completed(futures):
            fut.result()
            advance()
    return len(todo)


def inspect_granules(m: Manifest, refs: Mapping[str, GranuleRef], readers: Mapping[str, Any],
                     needed: Sequence[str], geolocation_role: str, store: AssetStore, *,
                     scorer_outputs: Sequence[BandSpec] = ()) -> Inspection:
    """The data-dependent checks of 09 section 5 / 12 section 7 against real granules, and the
    per-granule class resolution of 13 section 3 rule 2.

    - every role's `var` exists in its reader's `variables()` on one sample granule (the first
      that provides every needed role); roles that will be read agree on the sensor shape and are
      sensor-space;
    - band aliases resolve to an index (`match:` against `VarSpec.band_attrs`);
    - continuous layers take their dtype (and, for `bands: None` on a multi-band source, their
      band count) from the VarSpec;
    - a `scorer.<output>` layer is one band and takes its dtype from the scorer's declared
      `BandSpec` (`scorer_outputs`), which is how a change to it reaches `layers_hash`;
    - every categorical layer's class table is read from EVERY contributing granule, tables are
      grouped by fingerprint, and each distinct table is resolved into the enumeration - or, for
      `classes: source`, the identity enumeration of the first granule's table.
    """
    problems: list[str] = []
    roles = m.inputs.roles
    order = sorted(refs)
    opener = _Opener(store, readers)
    specs: dict[str, VarSpec] = {}
    try:
        # -- variables per role, on a sample granule (12 section 7)
        for name, role in roles.items():
            binding = RoleBinding.from_spec(role)
            sample = refs[order[0]]
            uri = role_uri(sample, binding)
            if uri is None:
                holder = next((g for g in order if role_uri(refs[g], binding) is not None), None)
                if holder is None:
                    problems.append(f"inputs.roles.{name}: no surviving granule provides an asset "
                                    f"for collection {role.collection!r}")
                    continue
                uri = role_uri(refs[holder], binding)
                sample = refs[holder]
            key = role_asset(sample, binding)
            reader, ctx = opener.open(role.collection, uri, sample.checksums.get(key) if key
                                      else None)
            variables = reader.variables(ctx)
            if role.var not in variables:
                problems.append(f"inputs.roles.{name}: variable {role.var!r} is not in "
                                f"{uri}; it has {sorted(variables)} (12 section 7)")
                continue
            specs[name] = variables[role.var]
        # only SENSOR roles share a sensor array, so only they must agree on its shape; an
        # ortho role's `shape` is its own ortho raster and would always disagree (12 section 2)
        sensor_needed = [r for r in needed
                         if getattr(readers[roles[r].collection], "space", "sensor") == "sensor"]
        read_shapes = {r: tuple(specs[r].shape[:2]) for r in sensor_needed if r in specs}
        if len(set(read_shapes.values())) > 1:
            problems.append(f"roles read together disagree on the sensor shape {read_shapes}; one "
                            "GLT indexes one sensor array (03 section 3)")
        if not sensor_needed:
            problems.append(
                f"every role read ({sorted(needed)}) is ortho-native; a run still needs a sensor "
                "role to build the GLT that decides which granules reach a block (03 section 3)")

        # -- `adopt` needs the product's own lookup table, on this run's lattice (03 section 3).
        # One header answers it for the whole run, so a grid that cannot be adopted fails here
        # rather than on the first regrid work item, before any granule is downloaded.
        if m.grid.regrid_method == "adopt" and geolocation_role in roles:
            binding = RoleBinding.from_spec(roles[geolocation_role])
            holder = next((g for g in order if role_uri(refs[g], binding) is not None), None)
            if holder is None:
                problems.append(f"grid.regrid_method: 'adopt' reads the lookup table from the "
                                f"geolocation role {geolocation_role!r}, which no surviving "
                                "granule provides")
            else:
                uri = role_uri(refs[holder], binding)
                asset = role_asset(refs[holder], binding)
                reader, gctx = opener.open(binding.collection, uri,
                                           refs[holder].checksums.get(asset) if asset else None)
                embedded = reader.glt(gctx) if hasattr(reader, "glt") else None
                if embedded is None:
                    problems.append(f"grid.regrid_method: 'adopt' needs the product's own lookup "
                                    f"table, but {uri} ships none (03 section 3)")
                else:
                    try:
                        lattice_offset(m.grid_def(), embedded.transform, embedded.crs)
                    except LatticeMismatch as exc:
                        problems.append(f"grid.regrid_method: 'adopt' cannot use {uri}: {exc}")

        if problems:
            raise PlanError("plan-time validation failed:\n  - " + "\n  - ".join(problems))
        # read_shapes holds SENSOR roles only, so this can never pick up an ortho raster's size
        # and hand it to EdgeTrim as the detector width
        sensor_shape = read_shapes.get(geolocation_role) or next(iter(read_shapes.values()))

        # -- aliases (11 section 5)
        aliases = {name: _resolve_alias(name, a, specs.get(a.role))
                   for name, a in m.inputs.band_aliases.items()}

        # -- the schema, resolved (13 sections 2-3)
        enums = m.enumerations()
        layers: list[LayerSpec] = []
        band_counts: dict[str, int] = {}
        remaps: dict[str, dict[str, Remap]] = {}
        class_tables: dict[str, dict[str, list[str]]] = {}
        table_sampling: dict[str, dict[str, Any]] = {}
        for layer in m.snapshot_schema().layers:
            if layer.source in BUILTIN_SOURCES:      # framework-provided: no role, one band
                band_counts[layer.name] = 1
                layers.append(layer)
                continue
            output = scorer_output(layer.source)
            if output is not None:                   # the scorer's emit(): one band, its dtype
                spec_out = next((b for b in scorer_outputs if b.name == output), None)
                if spec_out is None:
                    raise PlanError(f"snapshot.layers.{layer.name}: the scorer declares no "
                                    f"output {output!r} (04 section 4)")
                band_counts[layer.name] = 1
                # categorical: product ids of another layer's enumeration, filled in below
                layers.append(layer if layer.kind == "categorical"
                              else dataclasses.replace(layer, dtype=spec_out.dtype,
                                                       units=spec_out.units))
                continue
            src_role = role_of(m, layer.source)
            spec = specs[src_role]
            if layer.kind == "continuous":
                nb = 1
                if layer.source in roles and len(spec.shape) >= 3:
                    nb = int(spec.shape[2])
                    if layer.bands is not None:
                        bad = [b for b in layer.bands if not 0 <= b < nb]
                        if bad:
                            raise PlanError(f"snapshot.layers.{layer.name}: bands {bad} are "
                                            f"outside {spec.name!r}'s {nb} bands")
                        nb = len(layer.bands)
                band_counts[layer.name] = nb
                layers.append(dataclasses.replace(layer, dtype=layer.dtype or spec.dtype))
                continue
            if layer.source not in roles or roles[layer.source].class_table is None:
                raise PlanError(f"snapshot.layers.{layer.name}: a categorical layer's source must "
                                "be a role declaring class_table (11 section 9)")
            table_spec = roles[layer.source].class_table
            assert table_spec is not None
            if table_spec.source != "embedded":
                raise NotImplementedError(f"class_table.source {table_spec.source!r} is not in "
                                          "this slice; only embedded tables are (11 section 9)")
            binding = RoleBinding.from_spec(roles[layer.source])
            tables: dict[str, ClassTable] = {}
            by_granule: dict[str, str] = {}
            # one table per identity group (`class_table.identity`, 02 section 3): the first
            # granule of each group is read and the rest are assumed to match - an assumption
            # every worker checks before it uses a granule (12 section 7). No identity: every
            # granule is its own group and all of them are read. Against a catalogue source
            # each read is a download, so the samples are staged through a thread pool
            groups = identity_groups(refs, order, table_spec.identity)
            samples = [gids[0] for gids in groups.values()]
            what = (f"{len(samples)} sample(s) for {len(order)} granule(s), one per "
                    f"{'/'.join(table_spec.identity)}" if table_spec.identity
                    else f"every one of {len(order)} granule(s)")
            with console.progress(f"reading {layer.name} class tables: {what}",
                                  len(samples)) as advance:
                handles = _class_table_handles(store, readers[binding.collection], refs,
                                               samples, binding, advance)
            sampling: list[dict[str, Any]] = []
            for ident, gids in groups.items():
                gid = gids[0]
                uri = role_uri(refs[gid], binding)
                assert uri is not None  # needed roles were filtered on asset availability
                reader, ctx = opener.open_handle(binding.collection, uri, handles[gid])
                table = reader.class_table(ctx, table_spec.path, table_spec.key,
                                           table_spec.attributes)
                if table is None:
                    raise PlanError(f"granule {gid!r}: {uri} ships no class table at "
                                    f"{table_spec.path!r} (11 section 9)")
                fp = table.fingerprint()
                tables.setdefault(fp, table)
                for g in gids:
                    by_granule[g] = fp
                if table_spec.identity:
                    sampling.append({"identity": dict(zip(table_spec.identity, ident[1:],
                                                          strict=True))
                                     if ident[0] == "key" else None,
                                     "sampled": gid, "fingerprint": fp, "granules": len(gids)})
            class_tables[layer.name] = {fp: [g for g, f in by_granule.items() if f == fp]
                                        for fp in tables}
            if table_spec.identity:
                table_sampling[layer.name] = {"identity": list(table_spec.identity),
                                              "groups": sampling}
            enum = enums.get(layer.name)
            if enum is None:                      # classes: source
                enum = identity_enumeration(tables[by_granule[order[0]]])
            remaps[layer.name] = _resolve_tables(m, layer.name, enum, tables, by_granule)
            layers.append(dataclasses.replace(layer, classes=enum.class_table(),
                                              lumping=enum.fingerprint()))
            # every opened context of this layer's role is closed before the next layer's pass
            opener.close()
    finally:
        opener.close()

    # a categorical scorer output (`classes: layer:<name>`) shares that layer's resolved table;
    # it has no remap, because the scorer computed product ids, never raw classes
    by_name = {layer.name: layer for layer in layers}
    for i, layer in enumerate(layers):
        shared = m.snapshot.layers[layer.name].classes_layer
        if shared is not None:
            layers[i] = dataclasses.replace(layer, classes=by_name[shared].classes,
                                            lumping=by_name[shared].lumping)
    schema = SnapshotSchema(name=m.snapshot.name, layers=tuple(layers),
                            extends=tuple(m.snapshot.extends))
    validate_schema(schema)
    return Inspection(schema=schema, aliases=aliases, band_counts=band_counts, remaps=remaps,
                      class_tables=class_tables, table_sampling=table_sampling,
                      sensor_shape=sensor_shape,
                      staged=list(opener.staged), ranged=list(opener.ranged), specs=dict(specs))


#: `GranuleRef` columns a `class_table.identity` may name; any other name is a catalogue
#: attribute (`GranuleRef.attributes`), e.g. `SOFTWARE_DELIVERY_VERSION`.
IDENTITY_COLUMNS = ("collection", "collection_version", "build_version", "product_version",
                    "day_night")


def identity_groups(refs: Mapping[str, GranuleRef], order: Sequence[str],
                    identity: Sequence[str]) -> dict[tuple[str, ...], list[str]]:
    """Granules grouped by their values of `identity`, in `order`; the first of each group is
    the one the planner reads (02 section 3). A granule missing any value is its own group -
    an unknown identity is never assumed to match. Empty `identity`: one group per granule.
    A name that is neither a column nor an attribute of any granule is a typo and fails."""
    if identity:
        unknown = [n for n in identity if n not in IDENTITY_COLUMNS
                   and not any(n in refs[g].attributes for g in order)]
        if unknown:
            raise PlanError(f"class_table.identity names {unknown}, which is neither a granule "
                            f"column {list(IDENTITY_COLUMNS)} nor an attribute any contributing "
                            "granule carries (02 section 3)")
    groups: dict[tuple[str, ...], list[str]] = {}
    for gid in order:
        ref = refs[gid]
        values = [getattr(ref, n) if n in IDENTITY_COLUMNS else ref.attributes.get(n)
                  for n in identity]
        if identity and all(v not in (None, "") for v in values):
            key: tuple[str, ...] = ("key", *(str(v) for v in values))
        else:
            key = ("granule", gid)
        groups.setdefault(key, []).append(gid)
    return groups


def _class_table_handles(store: AssetStore, reader: GranuleReader,
                         refs: Mapping[str, GranuleRef], gids: Sequence[str],
                         binding: RoleBinding, on_done: Callable[[], None]
                         ) -> dict[str, AssetHandle]:
    """The network half of the class-table reads, in a thread pool (12 section 7). A reader
    declaring `range_prefetch` gets an unstaged `RangedAsset` with those ranges already fetched
    - the table without the file; any other reader, or a server refusing ranges, gets the
    asset staged as before. Parsing is left to the caller, serially: the format libraries share
    a libhdf5 that is not thread-safe."""
    prefetch = getattr(reader, "range_prefetch", None)

    def one(gid: str) -> tuple[str, AssetHandle]:
        uri = role_uri(refs[gid], binding)
        assert uri is not None
        key = role_asset(refs[gid], binding)
        checksum = refs[gid].checksums.get(key) if key else None
        try:
            if prefetch is not None:
                handle = store.open_ranged(uri, checksum=checksum)
                if isinstance(handle, RangedAsset):
                    try:
                        return gid, handle.warm(prefetch)
                    except RangeUnsupported:
                        pass
            return gid, store.open(uri, checksum=checksum)
        finally:
            on_done()

    with ThreadPoolExecutor(max_workers=PLAN_FETCH_WORKERS) as pool:
        return dict(pool.map(one, gids))


def _resolve_tables(m: Manifest, layer: str, enum: Enumeration, tables: Mapping[str, ClassTable],
                    by_granule: Mapping[str, str]) -> dict[str, Remap]:
    """The vintage check (02 section 3, 13 section 3): one fingerprint, or `allow_mixed_vintage`
    with every table resolving fully. Fails naming the offending fingerprints and granules."""
    if len(tables) > 1 and not m.allow_mixed_vintage:
        lines = [f"    {fp}: {len([g for g, f in by_granule.items() if f == fp])} granule(s), "
                 f"e.g. {next(g for g, f in by_granule.items() if f == fp)!r}" for fp in tables]
        raise PlanError(
            f"snapshot.layers.{layer}: contributing granules carry {len(tables)} different class "
            "tables (mixed vintage, 02 section 3). Set allow_mixed_vintage with a reason, or pin "
            "the selection. Fingerprints:\n" + "\n".join(lines))
    resolved: dict[str, Remap] = {}
    failures: list[str] = []
    for fp, table in tables.items():
        try:
            resolved[fp] = enum.resolve(table)
        except EnumerationError as e:
            gids = [g for g, f in by_granule.items() if f == fp]
            failures.append(f"table {fp} ({len(gids)} granule(s), e.g. {gids[0]!r}): {e}")
    if failures:
        raise PlanError(f"snapshot.layers.{layer}: class tables do not resolve into enumeration "
                        f"{enum.name!r} (13 section 3):\n  - " + "\n  - ".join(failures))
    return {gid: resolved[fp] for gid, fp in by_granule.items()}


# --------------------------------------------------------------------------------------- geometry
def tile_lonlat_bounds(tile: TileRef, pad: int = 0) -> Bbox:
    """The tile's bounds in EPSG:4326, grown by `pad` cells all round (`TileExtent`)."""
    w, s, e, n = TileExtent(tile, pad).bounds
    if is_lonlat(tile.grid.crs):
        return (w, s, e, n)
    return transform_bounds(tile.grid.crs, "EPSG:4326", w, s, e, n)


def block_lonlat_bounds(block: BlockRef) -> Bbox:
    t = block.transform
    win = block.window
    x0, y0 = t.c, t.f
    x1, y1 = t.c + win.width * t.a, t.f + win.height * t.e
    w, e = min(x0, x1), max(x0, x1)
    s, n = min(y0, y1), max(y0, y1)
    if is_lonlat(block.tile.grid.crs):
        return (w, s, e, n)
    return transform_bounds(block.tile.grid.crs, "EPSG:4326", w, s, e, n)


def boxes_meet(a: Bbox, b: Bbox) -> bool:
    return not (a[0] >= b[2] or a[2] <= b[0] or a[1] >= b[3] or a[3] <= b[1])


def granule_meets(ref: GranuleRef, box: Bbox) -> bool:
    gw, gs, ge, gn = ref.bbox
    w, s, e, n = box
    return not (gw > e or ge < w or gs > n or gn < s)


# ------------------------------------------------------------------------------------- the stage
def plan_run(manifest_path: Path | str, out_dir: Path | str | None = None,
             patches: Sequence[Path | str] = ()) -> PlanResult:
    """Plan one run. Writes `{run_dir}/manifest.merged.yaml`, `index.parquet`, `plan.json`,
    `work/*.jsonl` and `report.md`; `run_dir` defaults to `{root}/runs/{run_id}` where the root
    is `outputs.bucket` (a path relative to the manifest). Raises `PlanError` on anything a run
    could not survive; an exceeded budget is reported in the result, not raised."""
    manifest_path = Path(manifest_path).resolve()
    m = load_manifest(manifest_path, patches)
    problems = validate_static(m)
    if problems:
        raise PlanError("manifest is not runnable (09 section 5):\n  - " + "\n  - ".join(problems))

    ws = workspace_for(m)
    root = ws.path
    mhash = manifest_hash(m)
    # One clock reading for both, so the date in the run id is the date in the report and a run
    # started just before midnight cannot straddle two directories (09 section 5).
    planned_at = datetime.now(UTC)
    run_id = m.run_id_on(planned_at.date())
    if out_dir is not None and ws.remote:
        raise PlanError(f"--out is for a local root; outputs.bucket is {ws.uri}, where the run "
                        f"directory is {ws.uri}runs/{run_id}/ by definition (06 section 4)")
    run_dir = Path(out_dir).resolve() if out_dir is not None else root / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / MERGED_NAME).write_text(yaml.safe_dump(m.document(), sort_keys=False))

    grid = m.grid_def()
    tiles = m.tiles(grid)
    epochs = m.epochs()
    partial = m.partial_epochs()
    if partial:
        # A ragged window is nearly always an off-by-one in `time.end`, so say so loudly and
        # carry on rather than refusing: the cost is one epoch at the edge (09 section 5).
        log.warning("dropped %d partial epoch(s) shorter than %s, which would have voted on "
                    "less evidence than the rest: %s. Check time.end.",
                    len(partial), m.time.epoch,
                    ", ".join(f"{e.start.date()}..{e.end.date()}" for e in partial[:3]))
    periods = m.delivery_periods()

    # -- readers (12 section 3), geolocation role (03 section 3)
    overrides = dict(m.inputs.readers)
    readers: dict[str, Any] = {}
    for name, role in m.inputs.roles.items():
        try:
            readers[role.collection] = reader_for(role.collection, overrides)
        except (LookupError, ImportError, AttributeError) as e:
            raise PlanError(f"inputs.roles.{name}: {e}") from None
    try:
        geolocation_role = m.geolocation_role(lambda c: getattr(readers[c], "space", "sensor"))
    except ValueError as e:
        # every role is ortho-native. The GLT is what decides which granules reach a block
        # (03 section 3), and only a sensor role can build one - so this is a real limit, not a
        # missing default, and it says so rather than surfacing a ValueError from the model.
        raise PlanError(
            f"{e}\n\nEvery role this run reads is ortho-native (already on a map grid). A run "
            "still needs one sensor-space role: the GLT built from its geolocation is what "
            "decides which granules reach which block. Mosaicking a set of already-orthorectified "
            "files with no swath input is not built (12 section 2).") from None

    # -- the index (02 sections 3, 6): built when absent, and never planned against unless
    #    its recorded scope covers this manifest (a wider AOI or time window is a rebuild)
    idx_path = index_path(m)
    collections = sorted({r.collection for r in m.inputs.roles.values()})
    built = False
    if not idx_path.is_file():
        if m.inputs.source is not None:
            build_index_from_manifest(m, path=idx_path)      # local directory, or a scoped CMR query
            built = True
        else:
            raise PlanError(f"index {idx_path} does not exist and inputs.source is not set; build "
                            "it with `stratum index build` (12 section 5)")
    check_index_scope(m, idx_path, collections)
    frame = read_index(idx_path)
    aoi_boxes = m.aoi_boxes(grid)
    selected = query_index(frame, bbox=m.aoi_bbox(), start=m.time.start, end=m.time.end,
                           collections=collections)
    selected = pin_versions(m, selected)
    n_queried = int(selected["granule_id"].nunique())

    # -- filters (04 section 2, 02 section 4): per granule, and `on_missing: fail` is a plan
    #    refusal, not a traceback
    filters = build_filters(m)
    try:
        selected, reports = apply_filters(selected, filters)
    except FilterError as e:
        raise PlanError(f"granule_filter refused the selection: {e}") from None
    refs = granule_refs(selected)

    # -- the AOI is its tiles, not the box around them (09 section 4, 02 section 6): a granule
    #    in the gap between distant zones meets the query bbox but no tile, so no work item can
    #    read it; it must not be inspected, frozen, counted or budgeted
    #    A tile reaches `pad` cells past its edge when the scorer has a halo (01 section 4), so a
    #    granule that only meets that border still feeds the tile's edge blocks.
    scorer = instantiate("scorer", m.scorer.ref, m.scorer.params)
    pad = int(getattr(scorer.instance, "halo", 0) or 0)
    tile_boxes = [tile_lonlat_bounds(t, pad) for t in tiles]
    off_tile = [gid for gid, ref in refs.items()
                if not any(granule_meets(ref, tb) for tb in tile_boxes)]
    for gid in off_tile:
        del refs[gid]
    reports.append(FilterReport("meets a tile of the AOI", len(off_tile), None))

    # -- plugins (the scorer is above: its halo sizes the tiles) and the roles a granule must
    #    provide (12 section 7)
    masks = [instantiate("mask", mk.ref, mk.params) for mk in m.pixel_mask]
    reducer = instantiate("reducer", m.reducer.ref, m.reducer.params) if m.reducer else None
    needed = roles_needed(m, scorer, masks, geolocation_role)
    # the reader decides a role's SPACE (12 section 3 rule 1), and the planner records it so no
    # worker has to instantiate a reader to find out how to read a role
    bindings = {
        name: dataclasses.replace(
            RoleBinding.from_spec(role),
            space=str(getattr(readers[role.collection], "space", "sensor")),
            resampling=role.resampling)
        for name, role in m.inputs.roles.items()}
    lacking = [gid for gid, ref in refs.items()
               if any(role_uri(ref, bindings[r]) is None for r in needed)]
    for gid in lacking:
        del refs[gid]
    reports.append(FilterReport(f"provides an asset for every role read {needed}", len(lacking),
                                None))
    if partial:
        # A dropped partial epoch takes its granules with it (09 section 5): the index query
        # covers the whole time window, so they are selected, but no epoch will read them. A
        # reported row, only when there is a partial epoch to explain it.
        in_partial = [gid for gid, ref in refs.items()
                      if any(e.contains(_utc(ref.datetime)) for e in partial)]
        for gid in in_partial:
            del refs[gid]
        reports.append(FilterReport("falls in a whole epoch (partial epochs are dropped)",
                                    len(in_partial), None))
    if not refs:
        raise PlanError("no granule survives selection: nothing to run (check aoi, time, "
                        "granule_filter and the roles' collections)")
    selected = selected[selected["granule_id"].isin(list(refs))].reset_index(drop=True)

    # -- every granule falls in an epoch (11 section 4)
    outside = [gid for gid, ref in refs.items()
               if not any(e.contains(_utc(ref.datetime)) for e in epochs)]
    if outside:
        raise PlanError(f"{len(outside)} granule(s) fall outside every epoch, e.g. {outside[:3]} "
                        "(11 section 4)")

    # -- freeze (02 section 6)
    frozen_path, frozen_hash = freeze_index(selected, run_dir)

    # -- the budget gate (09 section 4) comes BEFORE the data-dependent checks: against a
    #    catalogue source those download real assets, and an over-budget plan that is going to
    #    be refused must not pay for a single byte first. `on_exceed: warn` proceeds.
    budget_problems: list[str] = []
    if len(tiles) > m.budget.max_tiles:
        budget_problems.append(f"{len(tiles)} tiles exceed budget.max_tiles {m.budget.max_tiles}")
    if len(refs) > m.budget.max_granules:
        budget_problems.append(f"{len(refs)} granules exceed budget.max_granules "
                               f"{m.budget.max_granules}")
    build_versions = dict(sorted(Counter(r.build_version for r in refs.values()).items()))
    collection_versions = {c: sorted(set(selected.loc[selected["collection"] == c,
                                                      "collection_version"].astype(str)))
                           for c in collections}
    asset_cache = asset_cache_for(root)
    doc: dict[str, Any] = {
        "plan_schema_version": PLAN_SCHEMA_VERSION,
        "run_id": run_id, "run_label": m.run_label, "manifest_hash": mhash,
        # durable names: what `plan.json` records must be the same on every machine, so a
        # bucket root records the URI and never this process's mirror (`stratum.storage`)
        "manifest_path": str(manifest_path), "root": ws.uri, "run_dir": ws.url(run_dir),
        "products_dir": ws.url(root / "products" / run_id),
        "planned_at": iso(planned_at),
        "tiles": [[t.tx, t.ty] for t in tiles],
        "epochs": [epoch_to_doc(e) for e in epochs],
        "epoch": str(m.time.epoch),
        "partial_epochs": [f"{e.start.date()}..{e.end.date()}" for e in partial],
        "periods": [period_to_doc(p) for p in periods],
        "index": {"source": str(idx_path), "built": built, "frozen": ws.url(frozen_path),
                  "hash": frozen_hash, "granule_count": len(refs),
                  "rows": len(selected)},
        "filters": [dataclasses.asdict(r) for r in reports],
        "build_versions": build_versions,
        "collection_versions": collection_versions,
        "budget": {"max_tiles": m.budget.max_tiles, "max_granules": m.budget.max_granules,
                   "max_vcpu_hours": m.budget.max_vcpu_hours, "on_exceed": m.budget.on_exceed,
                   "over": bool(budget_problems), "problems": budget_problems},
    }
    if budget_problems and m.budget.on_exceed != "warn":
        counts = {"tiles": len(tiles), "epochs": len(epochs), "periods": len(periods),
                  "blocks": 0, "granules": len(refs), "granules_queried": n_queried,
                  **{f"work_{s}": 0 for s in STAGES}}
        doc.update({"inspected": False, "counts": counts, "class_tables": {}, "band_counts": {},
                    "staging": {"asset_cache": str(asset_cache) if asset_cache is not None
                                else None, "assets": 0, "bytes": 0, "uris": []}})
        write_plan(run_dir, doc)
        report = render_report(doc)
        (run_dir / REPORT_NAME).write_text(report)
        ws.push_tree(run_dir)
        return PlanResult(run_id=run_id, run_dir=run_dir, root=root, document=doc,
                          report=report, over_budget=True, budget_problems=budget_problems,
                          counts=counts)

    # -- the data-dependent checks and per-granule class resolution. The store stages remote
    #    assets into the same node-local cache the workers use (12 section 4): a catalogue
    #    source pays for one geometry asset (the sample-asset check, 12 section 7) and every
    #    contributing granule's class-table asset (the vintage check, 02 section 3) here,
    #    and those are cache hits for the run
    store = AssetStore(asset_cache)
    store.sizes.update(asset_sizes(refs.values()))
    inspection = inspect_granules(m, refs, readers, needed, geolocation_role, store,
                                  scorer_outputs=scorer_outputs(scorer.instance))
    max_distance = resolve_max_distance(grid, m.grid.max_distance)

    # -- aux, DECLARED here and nothing more (05 section 5): each source is resolved to the
    #    identity the keys carry, so a typo fails before compute is provisioned, and no byte of
    #    a remote source is fetched. The run stages and warps it, before its first stage.
    aux_sources = declare_aux(m, store)

    # -- outputs, validated against the resolved schema now, not after regrid has run
    #    (07 section 3 "declared in the manifest and validated at plan time"; 12 section 7)
    outputs = outputs_document(m)
    try:
        check_formats(list(m.outputs.formats))
        build_mappers(outputs, inspection.schema)
    except (ValueError, TypeError, NotImplementedError) as e:
        raise PlanError(f"outputs are not publishable (07 section 3): {e}") from None
    ctx = PlanContext(
        grid=grid, cache=CacheRoot(ws), store=store, granules=refs,
        roles={name: bindings[name] for name in m.inputs.roles},
        aliases=inspection.aliases, geolocation_role=geolocation_role, schema=inspection.schema,
        scorer=scorer, masks=masks, remaps=inspection.remaps, max_distance=max_distance,
        regrid_method=m.grid.regrid_method, regrid_algo_version=REGRID_ALGO_VERSION,
        reader_overrides=overrides, aux_sources=aux_sources, reducer=reducer,
        table_probes={name: ClassTableProbe(path=r.class_table.path, key=r.class_table.key,
                                            attributes=tuple(r.class_table.attributes))
                      for name, r in m.inputs.roles.items() if r.class_table is not None})

    # -- work lists (08 section 1)
    work = build_work_lists(ctx, refs, tiles, epochs, periods, aoi_boxes, geolocation_role)
    for stage in STAGES:
        write_work(run_dir, stage, work[stage])
    blocks = {(tuple(it["tile"]), tuple(it["block"])) for it in work["resolve"]}

    counts = {"tiles": len(tiles), "epochs": len(epochs), "periods": len(periods),
              "blocks": len(blocks), "granules": len(refs), "granules_queried": n_queried,
              **{f"work_{s}": len(work[s]) for s in STAGES}}

    # -- the ROM (08 section 2): what this will cost, before it costs it. The second budget
    #    gate: `max_vcpu_hours` can only be checked once every work item is known
    rom = estimate_run(ctx, work, tiles, refs, selected, inspection, needed)
    if m.budget.max_vcpu_hours is not None and rom["cpu_hours"] > m.budget.max_vcpu_hours:
        budget_problems.append(f"an estimated {rom['cpu_hours']:.0f} CPU-hours exceed "
                               f"budget.max_vcpu_hours {m.budget.max_vcpu_hours}")
        doc["budget"].update(over=True, problems=budget_problems)
    doc.update({
        "inspected": True,
        "context": context_to_doc(ctx),
        "outputs": outputs,
        "band_counts": inspection.band_counts,
        # remote assets the planner staged (12 section 4 / 7); the cache directory is where
        # bytes land and enters no key
        "staging": {"asset_cache": str(asset_cache) if asset_cache is not None else None,
                    "assets": len(inspection.staged),
                    "bytes": int(sum(a["bytes"] for a in inspection.staged)),
                    "uris": [a["uri"] for a in inspection.staged],
                    # class tables read over byte ranges: nothing written to the cache
                    "ranged": {"assets": len(inspection.ranged),
                               "requests": int(sum(a["requests"] for a in inspection.ranged)),
                               "bytes": int(sum(a["bytes"] for a in inspection.ranged)),
                               "file_bytes": int(sum(a["size"] for a in inspection.ranged))}},
        "class_tables": inspection.class_tables,
        "class_table_sampling": inspection.table_sampling,
        "estimate": rom,
        # what a plugin may reach, and the CONTENT it was keyed on (05 section 5, 06 section 2)
        "aux": {"sources": {a: {"uri": src.uri, "kind": src.kind,
                                "resampling": src.resampling, "digest": src.digest}
                            for a, src in sorted(aux_sources.items())}},
        "counts": counts,
    })
    write_plan(run_dir, doc)
    report = render_report(doc)
    (run_dir / REPORT_NAME).write_text(report)
    # the run directory is the run's durable record - the merged manifest, the frozen index, the
    # plan and the work lists. A worker rebuilds everything from it, so it goes up before any
    # work item is dispatched (08 section 1).
    ws.push_tree(run_dir)
    return PlanResult(run_id=run_id, run_dir=run_dir, root=root, document=doc, report=report,
                      over_budget=bool(budget_problems), budget_problems=budget_problems,
                      counts=counts)


def _utc(when: datetime) -> datetime:
    return when.replace(tzinfo=UTC) if when.tzinfo is None else when.astimezone(UTC)


def outputs_document(m: Manifest) -> dict[str, Any]:
    """The `outputs` block as plan.json carries it and publish reads it: the keys the YAML
    actually wrote (`exclude_unset`), so a model default that belongs to another mapper -
    `nodata` and `on_unmapped` are the categorical mapper's - is never handed to the continuous
    one, which refuses unknown keys (07 section 3). Defaults publish and the model share
    (`formats: [cog]`, `stac: true`, `on_unmapped: fail`) are applied by publish. A `@ref:`
    `colors` is replaced by the colours it names, so a worker never needs the file."""
    doc = strip_none(m.outputs.model_dump(mode="json", by_alias=True, exclude_unset=True))
    if "colors" in doc:
        doc["colors"] = {k: list(v) for k, v in (m.output_colors() or {}).items()}
    return doc


def strip_none(doc: Any) -> Any:
    """Drop None-valued keys and an empty `params` (the model's default for a config mapper,
    which takes none), recursively: publish reads `outputs` as the YAML was written, where an
    omitted key means "default" (07 section 3)."""
    if isinstance(doc, Mapping):
        return {k: strip_none(v) for k, v in doc.items()
                if v is not None and not (k == "params" and isinstance(v, Mapping) and not v)}
    if isinstance(doc, list):
        return [strip_none(v) for v in doc]
    return doc


def build_work_lists(ctx: PlanContext, refs: Mapping[str, GranuleRef], tiles: Sequence[TileRef],
                     epochs: Sequence[Epoch], periods: Iterable[Any], aoi_boxes: Sequence[Bbox],
                     geolocation_role: str) -> dict[str, list[dict[str, Any]]]:
    """The four work lists (08 section 1):

    regrid   every (granule, tile) whose bbox meets the tile grown by the scorer halo (the GLT's
             `TileExtent`), with the geolocation role's asset;
    resolve  every (tile, epoch, block) whose block meets the AOI and has >= 1 candidate;
    reduce   every (tile, block, period) with >= 1 resolve item among the period's epochs,
             listing exactly those epochs (an epoch with no candidates has no snapshot);
    publish  every (tile, period) with >= 1 reduce item.
    """
    geo = ctx.roles[geolocation_role]
    halo = int(getattr(ctx.scorer.instance, "halo", 0) or 0)
    regrid: list[dict[str, Any]] = []
    resolve_items: list[dict[str, Any]] = []
    reduce_items: list[dict[str, Any]] = []
    publish: list[dict[str, Any]] = []
    for tile in tiles:
        tb = tile_lonlat_bounds(tile, halo)
        for gid in sorted(refs):
            ref = refs[gid]
            if not granule_meets(ref, tb):
                continue
            uri = role_uri(ref, geo)
            assert uri is not None
            asset = next((k.split("/", 1)[-1] for k, v in ref.assets.items() if v == uri), "")
            regrid.append({"granule_id": gid, "collection": geo.collection, "asset": asset,
                           "uri": uri, "tile": [tile.tx, tile.ty]})
        per_block: dict[tuple[int, int], list[Epoch]] = {}
        for block in tile.blocks():
            core = block_lonlat_bounds(block)
            if not any(boxes_meet(core, box) for box in aoi_boxes):
                continue
            haloed = BlockRef(tile, block.bx, block.by, halo=halo)
            for epoch in epochs:
                found = candidates(ctx, haloed, epoch)
                if found:
                    # `candidates` is for the estimate (08 section 2); a worker re-derives the
                    # set itself and never reads this
                    resolve_items.append({"tile": [tile.tx, tile.ty],
                                          "epoch": epoch_to_doc(epoch),
                                          "block": [block.bx, block.by],
                                          "candidates": len(found)})
                    per_block.setdefault((block.bx, block.by), []).append(epoch)
        for period in periods:
            any_block = False
            for (bx, by), block_epochs in sorted(per_block.items(), key=lambda kv: (kv[0][1],
                                                                                    kv[0][0])):
                inside = [e for e in block_epochs if e in period.epochs]
                if not inside:
                    continue
                any_block = True
                reduce_items.append({"tile": [tile.tx, tile.ty], "block": [bx, by],
                                     "period": [iso(period.start), iso(period.end)],
                                     "epochs": [epoch_to_doc(e) for e in inside]})
            if any_block:
                publish.append({"tile": [tile.tx, tile.ty],
                                "period": [iso(period.start), iso(period.end)]})
    return {"regrid": regrid, "resolve": resolve_items, "reduce": reduce_items,
            "publish": publish}


def estimate_run(ctx: PlanContext, work: Mapping[str, Sequence[Mapping[str, Any]]],
                 tiles: Sequence[TileRef], refs: Mapping[str, GranuleRef], selected: Any,
                 inspection: Inspection, needed: Sequence[str]) -> dict[str, Any]:
    """`stratum.plan.estimate` over this plan's work lists: each regrid item's tile cover, each
    resolve item's candidate count, the schema's bytes per cell, and the catalogue's file sizes
    for every asset a role reads (`size:<asset>`, CMR only - None when any is unknown)."""
    by_tile = {(t.tx, t.ty): t for t in tiles}
    overlaps = [bbox_overlap(refs[it["granule_id"]].bbox, tile_lonlat_bounds(by_tile[tuple(it["tile"])]))
                for it in work["regrid"]]
    grid = ctx.grid
    tile_cells = (round(grid.tile_size / abs(grid.resolution[0]))
                  * round(grid.tile_size / abs(grid.resolution[1])))
    wanted = {(ctx.roles[r].collection, ctx.roles[r].asset) for r in needed}
    total, unknown = 0, 0
    for row in selected.itertuples(index=False):
        assets, attrs = dict(row.assets), dict(row.attributes)
        for collection, asset in wanted:
            if collection != row.collection or not assets:
                continue
            size = attrs.get(f"size:{asset or min(assets)}")
            if size is None:
                unknown += 1
            else:
                total += int(size)
    bytes_per_cell = layer_bytes_per_cell(inspection.schema.layers, inspection.band_counts)
    stack_kept: int | None = None
    halo_cells: int | None = None
    if scorer_capability(ctx.scorer.instance) == "stack":
        stack_kept = stack_kept_bytes_per_cell(ctx, inspection.specs, bytes_per_cell,
                                               inspection.band_counts)
        halo = int(getattr(ctx.scorer.instance, "halo", 0) or 0)
        halo_cells = (grid.block_size + 2 * halo) ** 2
    return estimate(tile_cells=tile_cells, block_cells=grid.block_size ** 2,
                    bytes_per_cell=bytes_per_cell,
                    stack_kept_bytes_per_cell=stack_kept, halo_block_cells=halo_cells,
                    regrid_overlaps=overlaps,
                    resolve_candidates=[int(it.get("candidates", 1)) for it in work["resolve"]],
                    reduce_items=len(work["reduce"]), publish_items=len(work["publish"]),
                    ortho_roles=sum(1 for r in needed if ctx.roles[r].space == "ortho"),
                    download_bytes=None if unknown else total)


def stack_kept_bytes_per_cell(ctx: PlanContext, specs: Mapping[str, VarSpec],
                              layer_bytes: int, band_counts: Mapping[str, int] | None = None
                              ) -> int:
    """Bytes a `stack` resolve keeps per cell per observation (04 section 4): each role the
    scorer keeps whole (dtype size x band count), one band of each alias it copies, the schema
    layers - less those served from a kept band (`stack_shared_layers`), which hold no buffer
    of their own - and one byte each for `valid` and `interpolated`."""
    def size(role: str, whole: bool) -> int:
        spec = specs.get(role)
        if spec is None:
            return 4
        nb = int(spec.shape[2]) if whole and len(spec.shape) >= 3 else 1
        return dtype_bytes(spec.dtype) * nb

    keep_roles, copy_aliases = ctx.stack_keep()
    total = sum(size(r, True) for r in keep_roles)
    total += sum(size(role, False) for role in copy_aliases.values())
    shared = set(ctx.stack_shared_layers())
    if shared:
        layer_bytes -= layer_bytes_per_cell(
            [layer for layer in ctx.schema.layers if layer.name in shared], band_counts or {})
    return total + max(layer_bytes, 0) + 2


#: Above this fraction of the Lambda default memory the report warns about a stack resolve peak.
STACK_MEMORY_WARN_FRACTION = 0.75


# ---------------------------------------------------------------------------------------- report
def render_report(doc: Mapping[str, Any]) -> str:
    """The dry-run report (09 section 4, 10 section 5): counts, what each filter removed, the
    builds consumed, the class-table fingerprints validated, and the budget."""
    c = doc["counts"]
    b = doc["budget"]
    lines = [
        f"# Stratum plan report: {doc['run_id']}", "",
        f"- manifest: `{doc['manifest_path']}`",
        f"- manifest_hash: `{doc['manifest_hash']}`",
        f"- root: `{doc['root']}`",
        f"- run_dir: `{doc['run_dir']}`",
        f"- planned_at: {doc['planned_at']}", "",
        "## Selection", "",
        f"- index: `{doc['index']['source']}`" + (" (built by plan from inputs.source)"
                                                  if doc['index']['built'] else ""),
        f"- frozen index: `{doc['index']['frozen']}` `{doc['index']['hash']}`",
        f"- granules in AOI x time: {c['granules_queried']}",
        f"- granules after filters: {c['granules']} ({doc['index']['rows']} index rows)", "",
        "| filter | removed | on_missing |", "|---|---|---|",
    ]
    for f in doc["filters"]:
        lines.append(f"| {f['describe']} | {f['removed']} | {f['on_missing'] or '-'} |")
    lines += ["", "### Build versions consumed", ""]
    lines += [f"- `{bv or '(none)'}`: {n} granule(s)" for bv, n in doc["build_versions"].items()]
    lines += ["", "### Collection versions", ""]
    lines += [f"- {col}: {', '.join(v) or '-'}" for col, v in doc["collection_versions"].items()]
    lines += ["", "### Class-table fingerprints (the vintage check, 02 section 3)", ""]
    if doc.get("inspected") is False:
        lines.append("- not checked: the plan is over budget and was refused before the "
                     "data-dependent checks, so nothing was opened or downloaded (09 section 4)")
    elif not doc["class_tables"]:
        lines.append("- no categorical layers")
    for layer, tables in doc["class_tables"].items():
        sampling = (doc.get("class_table_sampling") or {}).get(layer)
        for fp, gids in tables.items():
            lines.append(f"- {layer}: `{fp}` on {len(gids)} granule(s)")
        if sampling is None:
            lines.append(f"  - read from every granule ({layer}'s role declares no "
                         "class_table.identity)")
            continue
        ident = "/".join(sampling["identity"])
        lines.append(f"  - read from {len(sampling['groups'])} sample(s), one per {ident}; "
                     "the rest are assumed to match and each worker confirms its own")
        for g in sampling["groups"]:
            label = (", ".join(f"{k}={v}" for k, v in g["identity"].items())
                     if g["identity"] else f"{ident} unknown")
            lines.append(f"    - {label}: `{g['fingerprint']}` from `{g['sampled']}`, "
                         f"{g['granules']} granule(s)")
    staging = doc.get("staging") or {}
    ranged = staging.get("ranged") or {}
    if staging.get("assets") or ranged.get("assets"):
        lines += ["", "### Remote reads at plan time (12 section 7)", ""]
    if staging.get("assets"):
        lines.append(f"- staged: {staging['assets']} asset(s), {staging['bytes'] / 1e6:.0f} MB, "
                     f"into `{staging['asset_cache']}` - the sample-asset check, and any class "
                     "table that could not be range-read. A local run reuses them; a remote "
                     "executor's workers stage their own")
    if ranged.get("assets"):
        lines.append(f"- range-read, not staged: {ranged['assets']} class table(s) in "
                     f"{ranged['requests']} request(s), {ranged['bytes'] / 1e6:.1f} MB of "
                     f"{ranged['file_bytes'] / 1e6:.0f} MB of files")
    if doc.get("partial_epochs"):
        lines += ["", "> **Dropped partial epoch(s):** " + ", ".join(doc["partial_epochs"])
                  + f" - shorter than `{doc['epoch']}`, so they would have voted on less "
                  "evidence than the rest. Check `time.end`.", ""]
    lines += ["", "## Fan-out", "",
              f"- tiles: {c['tiles']}", f"- epochs: {c['epochs']}", f"- periods: {c['periods']}",
              f"- blocks with observations: {c['blocks']}", ""]
    if doc.get("inspected") is False:
        lines.append("- work lists not written: the plan was refused at the budget gate")
    else:
        lines += ["| stage | work items |", "|---|---|"]
        lines += [f"| {s} | {c[f'work_{s}']} |" for s in STAGES]
    rom = doc.get("estimate")
    if rom:
        lines += render_estimate(rom)
    status = ("OVER BUDGET" if b["over"] else "within budget")
    vcpu = f"~{rom['cpu_hours']:.1f} (estimated)" if rom else "not estimated"
    lines += ["", "## Budget", "",
              f"- tiles: {c['tiles']} / {b['max_tiles']}",
              f"- granules: {c['granules']} / {b['max_granules']}",
              f"- vcpu hours: {vcpu} / {b['max_vcpu_hours']}",
              f"- status: {status} (on_exceed: {b['on_exceed']})"]
    lines += [f"  - {p}" for p in b["problems"]]
    return "\n".join(lines) + "\n"


def render_estimate(rom: Mapping[str, Any]) -> list[str]:
    """The report's ROM section: per-stage CPU time, Lambda dollars, downloads, disk."""
    lo, hi = rom["range_factor"]
    h = rom["cpu_hours"]
    lam = rom["lambda"]
    usd = lam["usd"]
    written = rom["footprint_bytes"]
    parts = ", ".join(f"{k} {fmt_bytes(v)}" for k, v in written.items() if v)
    lines = ["", f"## Estimate (rough order of magnitude, x{lo:g} to x{hi:g})", "",
             "| stage | items | CPU time | longest item |", "|---|---|---|---|"]
    for stage in STAGES:
        lines.append(f"| {stage} | {rom['items'][stage]} | "
                     f"{fmt_hours(rom['cpu_seconds'][stage] / 3600)} | "
                     f"{rom['longest_item_seconds'][stage]:.1f} s |")
    lines += [
        "",
        f"- compute: ~{fmt_hours(h)} CPU ({fmt_hours(h * lo)} - {fmt_hours(h * hi)})",
        (f"- on Lambda at {lam['memory_mb']} MB: ~${usd[1]:,.2f} (${usd[0]:,.2f} - "
         f"${usd[2]:,.2f}) for {sum(rom['items'].values()):,} invocations"),
        f"- downloads (each needed file once): {fmt_bytes(rom['download_bytes'])}",
        f"- written to the storage root: {fmt_bytes(sum(written.values()))} ({parts})",
        (f"- calibrated on {rom['calibration']}. A run with aux, ortho roles or masks the "
         "calibration run lacked can sit at the top of the range or past it"),
    ]
    if rom.get("stack_peak_bytes") is not None:
        peak = rom["stack_peak_bytes"]
        mb = DEFAULT_LAMBDA_MEMORY_MB
        lines.append(f"- resolve (stack): ~{fmt_bytes(peak)} peak per item at "
                     f"{rom['stack_max_candidates']} candidates; Lambda default {mb} MB. The "
                     "scorer's own work over the stack is not priced")
        if peak > STACK_MEMORY_WARN_FRACTION * mb * 1024 * 1024:
            lines.append(f"- WARNING: the stack resolve peak is over "
                         f"{STACK_MEMORY_WARN_FRACTION:.0%} of the Lambda default memory; "
                         "lower block_size")
    return lines


__all__ = [
    "IDENTITY_COLUMNS", "PLAN_FETCH_WORKERS", "Inspection", "PlanResult", "block_lonlat_bounds",
    "build_index_from_manifest", "build_work_lists", "check_index_scope", "identity_groups",
    "index_path", "index_scope", "inspect_granules", "instantiate", "is_uri",
    "local_patterns", "local_source", "outputs_document", "pin_role_versions", "pin_versions",
    "plan_run", "render_report", "resolve_local", "roles_needed", "source_from_manifest",
    "source_patterns", "storage_root", "strip_none", "tile_lonlat_bounds", "workspace_for",
]
