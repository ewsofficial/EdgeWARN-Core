"""SQLite source of truth for StormProb inputs and cycle publication.

Only the EdgeWARN publication process opens a writer. Readers use SQLite's
read-only URI and get a consistent WAL snapshot for each query. JSON cell
snapshots are retained solely as compatibility projections for legacy clients.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import sqlite3
import struct
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

import util.file as fs
from util import fastjson

from .features import HISTORY_STEPS, N_CURRENT, feature_order_checksum
from .geometry import N_RAYS
from .records import SCHEMA_VERSION, build_observation_record

DB_VERSION = 1
LEADS = (15, 30, 45, 60)
PENDING_MODEL_VERSION = "stormprob-pending/v1"
# Row limit model_inputs uses to read a cell's complete committed track.
FULL_HISTORY_LIMIT = 1_000_000

_PROJECTION_INDEX_SQL = """
    CREATE INDEX IF NOT EXISTS observations_cycle_cell
        ON cell_observations(cycle_id,cell_id);
    CREATE INDEX IF NOT EXISTS cycles_published
        ON cycles(state,projection_state,cycle_id,committed_at);
"""

_SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS cycles (
        cycle_id TEXT PRIMARY KEY, analysis_time TEXT NOT NULL,
        source_manifest_json TEXT NOT NULL, state TEXT NOT NULL,
        projection_hash TEXT, projection_json TEXT, projection_path TEXT,
        projection_state TEXT NOT NULL DEFAULT 'none',
        committed_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS cell_observations (
        cell_id TEXT NOT NULL, analysis_time TEXT NOT NULL,
        feature_schema_version TEXT NOT NULL, cycle_id TEXT NOT NULL,
        lineage_json TEXT NOT NULL, centroid_json TEXT NOT NULL,
        polygon_json TEXT NOT NULL, geometry_status TEXT NOT NULL,
        inference_ready INTEGER NOT NULL, reasons_json TEXT NOT NULL,
        legacy_projection_json TEXT NOT NULL,
        PRIMARY KEY(cell_id,analysis_time,feature_schema_version),
        FOREIGN KEY(cycle_id) REFERENCES cycles(cycle_id)
    );
    CREATE INDEX IF NOT EXISTS observation_history
        ON cell_observations(cell_id,analysis_time DESC);
    CREATE TABLE IF NOT EXISTS feature_values (
        cell_id TEXT NOT NULL, analysis_time TEXT NOT NULL,
        feature_schema_version TEXT NOT NULL, order_checksum TEXT NOT NULL,
        values_f32 BLOB NOT NULL, raw_values_json TEXT NOT NULL,
        units_json TEXT NOT NULL, quality_json TEXT NOT NULL,
        source_times_json TEXT NOT NULL,
        PRIMARY KEY(cell_id,analysis_time,feature_schema_version),
        FOREIGN KEY(cell_id,analysis_time,feature_schema_version)
            REFERENCES cell_observations(cell_id,analysis_time,feature_schema_version)
            ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS radial_profiles (
        cell_id TEXT NOT NULL, analysis_time TEXT NOT NULL,
        feature_schema_version TEXT NOT NULL, radii_f32 BLOB NOT NULL,
        log_area REAL, area_km2 REAL NOT NULL,
        PRIMARY KEY(cell_id,analysis_time,feature_schema_version),
        FOREIGN KEY(cell_id,analysis_time,feature_schema_version)
            REFERENCES cell_observations(cell_id,analysis_time,feature_schema_version)
            ON DELETE CASCADE
    );
    CREATE TABLE IF NOT EXISTS forecasts (
        cell_id TEXT NOT NULL, analysis_time TEXT NOT NULL,
        lead_minutes INTEGER NOT NULL, model_version TEXT NOT NULL,
        radial_checkpoint_id TEXT, motion_checkpoint_id TEXT,
        cycle_id TEXT NOT NULL, status TEXT NOT NULL, reason TEXT,
        east_km REAL, north_km REAL, centroid_json TEXT,
        polygon_json TEXT, probability_threshold REAL,
        metadata_json TEXT NOT NULL,
        PRIMARY KEY(cell_id,analysis_time,lead_minutes,model_version),
        FOREIGN KEY(cycle_id) REFERENCES cycles(cycle_id),
        CHECK(lead_minutes IN (15,30,45,60))
    );
    CREATE TABLE IF NOT EXISTS legacy_sources (
        path TEXT PRIMARY KEY, sha256 TEXT NOT NULL,
        entry_count INTEGER NOT NULL, imported_count INTEGER NOT NULL,
        imported_at TEXT NOT NULL
    );
"""

logger = logging.getLogger(__name__)


def database_path(base_dir: Path | str | None = None) -> Path:
    return Path(base_dir if base_dir is not None else fs.BASE_DIR) / "data" / "stormprob" / "stormprob.sqlite3"


def stormprob_fields_dir(base_dir: Path | str | None = None) -> Path:
    """Directory holding published swept-probability field artifacts."""
    return Path(base_dir if base_dir is not None else fs.BASE_DIR) / "data" / "stormprob" / "fields"


def field_path(cycle_id: Any, base_dir: Path | str | None = None) -> Path:
    """Published field path for one cycle, keyed by canonical ``YYYYMMDD-HHMMSS``.

    The key matches the stormcell snapshot name and ``stormcell_index.json`` so
    one index entry resolves both artifacts.
    """
    from .field import cycle_key

    return stormprob_fields_dir(base_dir) / f"stormprob_field_{cycle_key(cycle_id)}.bin.gz"


def _json(value: Any) -> str:
    return json.dumps(value, allow_nan=False, separators=(",", ":"), sort_keys=True, default=str)


_JSON_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
# Every JSON string or number value of an "id" key. Inside a JSON string a
# quote is always escaped, so '"id"' followed by ':' only occurs as a key.
_PROJECTION_ID_VALUE = re.compile(r'"id"[ \t\n\r]*:[ \t\n\r]*("(?:[^"\\]|\\.)*"|[-+0-9.eE]+)')
_UNUSUAL_ID_CHARS = frozenset("\"'\\[]{}")
_UNUSUAL_ID_SPELLINGS = frozenset({
    "true", "false", "none", "null", "nan", "-nan", "inf", "-inf", "+inf",
    "infinity", "-infinity", "+infinity",
})


def _projection_needles(cell_ids) -> frozenset[str] | None:
    """JSON spellings an ``"id"`` value takes when its ``str()`` is a listed id.

    A projection cell's id is a JSON string (``json.dumps(id)``) or, when the
    id is a plain JSON number, the bare literal. Returns ``None`` when an id
    could be spelled some other way (non-ASCII, quotes, brackets, whitespace,
    or a true/null/NaN/infinity spelling), so the caller parses everything.
    """
    needles = set()
    for cell_id in cell_ids:
        if (not cell_id.isascii() or not cell_id.isprintable()
                or any(char.isspace() or char in _UNUSUAL_ID_CHARS for char in cell_id)
                or cell_id.lower() in _UNUSUAL_ID_SPELLINGS):
            return None
        needles.add(json.dumps(cell_id))
        if _JSON_NUMBER.fullmatch(cell_id):
            needles.add(cell_id)
    return frozenset(needles)


def _may_hold_ids(text: Any, needles: frozenset[str] | None) -> bool:
    """False only when JSON ``text`` has no ``"id"`` value spelled as a needle."""
    if needles is None or not isinstance(text, str):
        return True
    return not needles.isdisjoint(_PROJECTION_ID_VALUE.findall(text))


_PASS_THROUGH = frozenset({str, int, bool, type(None)})


def clean_projection(value: Any) -> Any:
    """Keep legacy projections JSON-safe without changing model input vectors.

    Exact built-in types are handled inline, without a call per leaf; any
    other type (subclasses, numpy scalars, ...) takes ``_clean_general``,
    which is the original ``isinstance`` walk.
    """
    kind = type(value)
    if kind is dict:
        return {(key if type(key) is str else str(key)):
                (item if type(item) in _PASS_THROUGH
                 else (item if math.isfinite(item) else None) if type(item) is float
                 else clean_projection(item))
                for key, item in value.items()}
    if kind is list or kind is tuple:
        return [item if type(item) in _PASS_THROUGH
                else (item if math.isfinite(item) else None) if type(item) is float
                else clean_projection(item)
                for item in value]
    if kind is float:
        return value if math.isfinite(value) else None
    if kind in _PASS_THROUGH:
        return value
    return _clean_general(value)


def _clean_general(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): clean_projection(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_projection(item) for item in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def clean_public_projection(value: Any) -> Any:
    """Apply the operational public contract to derived cell projections."""
    value = clean_projection(value)
    if not isinstance(value, dict):
        return value
    modules = value.get("modules")
    stormprob = modules.get("StormProb") if isinstance(modules, dict) else None
    if isinstance(stormprob, dict):
        public = {
            "status": stormprob.get("status"),
            "analysis_time": stormprob.get("analysis_time"),
            "leads": [],
        }
        for lead in stormprob.get("leads", []):
            if not isinstance(lead, dict):
                continue
            item = {
                "lead_minutes": lead.get("lead_minutes"),
                "valid_time": lead.get("valid_time"),
                "status": lead.get("status"),
            }
            if lead.get("status") == "ok":
                for key in ("east_km", "north_km", "predicted_centroid", "polygon", "population"):
                    item[key] = lead.get(key)
            else:
                item["reason"] = lead.get("reason")
            public["leads"].append(item)
        modules["StormProb"] = public
    return value


def normalize_time(value: Any) -> str:
    if isinstance(value, datetime):
        moment = value
    else:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _finite_vector(values: Any, count: int) -> bytes:
    if not isinstance(values, (list, tuple)) or len(values) != count:
        raise ValueError(f"expected {count} vector elements")
    floats = [float(value) for value in values]
    if not all(math.isfinite(value) for value in floats):
        raise ValueError("non-finite model vector")
    return struct.pack(f"<{count}f", *floats)


def _unpack(data: bytes, count: int) -> list[float]:
    if len(data) != 4 * count:
        raise ValueError("corrupt float32 vector length")
    return list(struct.unpack(f"<{count}f", data))


def _forecast_key(forecast: dict) -> tuple[str, str, str, int]:
    return (
        str(forecast["cell_id"]),
        normalize_time(forecast["analysis_time"]),
        str(forecast["model_version"]),
        int(forecast["lead_minutes"]),
    )


def _normalize_forecasts(forecasts: list[dict]) -> list[dict]:
    """Collapse identical forecast keys and reject conflicting payloads."""
    unique: dict[tuple[str, str, str, int], dict] = {}
    for forecast in forecasts:
        key = _forecast_key(forecast)
        prior = unique.get(key)
        if prior is None:
            unique[key] = forecast
            continue
        if prior != forecast:
            raise ValueError(
                "conflicting duplicate forecast key "
                f"cell_id={key[0]!r}, analysis_time={key[1]!r}, "
                f"model_version={key[2]!r}, lead_minutes={key[3]}; "
                f"first={_json(clean_projection(prior))}; "
                f"duplicate={_json(clean_projection(forecast))}"
            )
        logger.warning(
            "Deduplicated identical StormProb forecast key "
            "cell_id=%r, analysis_time=%r, model_version=%r, lead_minutes=%d",
            *key,
        )
    return list(unique.values())


def _scrub_cycle_projections(db: sqlite3.Connection, inactive_ids: set[str]) -> int:
    """Remove pruned cell ids from saved cycle projections."""
    projections_removed = 0
    # Scrub every saved cycle projection, including older replayed snapshots
    # whose observation row was later upserted elsewhere. Text with no "id"
    # value spelled like a pruned id cannot hold a pruned cell, so it is not
    # parsed.
    needles = _projection_needles(inactive_ids)
    last_cycle_id = None
    while True:
        if last_cycle_id is None:
            rows = db.execute("""SELECT cycle_id,projection_json FROM cycles
                WHERE projection_json IS NOT NULL ORDER BY cycle_id LIMIT 100""").fetchall()
        else:
            rows = db.execute("""SELECT cycle_id,projection_json FROM cycles
                WHERE projection_json IS NOT NULL AND cycle_id > ?
                ORDER BY cycle_id LIMIT 100""", (last_cycle_id,)).fetchall()
        if not rows:
            break
        last_cycle_id = rows[-1]["cycle_id"]
        for row in rows:
            text = row["projection_json"]
            if not _may_hold_ids(text, needles):
                continue
            try:
                projection = fastjson.loads(text)
            except (TypeError, ValueError):
                continue
            if not isinstance(projection, list):
                continue
            retained = [
                cell for cell in projection
                if not isinstance(cell, dict)
                or str(cell.get("id")) not in inactive_ids
            ]
            if len(retained) == len(projection):
                continue
            db.execute(
                "UPDATE cycles SET projection_json=?,projection_hash=NULL WHERE cycle_id=?",
                (_json(retained), row["cycle_id"]),
            )
            projections_removed += 1
    return projections_removed


class StormProbRepository:
    def __init__(self, base_dir: Path | str | None = None):
        self.path = database_path(base_dir)

    @contextmanager
    def reader(self) -> Iterator[sqlite3.Connection]:
        if not self.path.exists():
            raise FileNotFoundError(self.path)
        db = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA query_only=ON")
            yield db
        finally:
            db.close()

    @contextmanager
    def writer(self) -> Iterator[sqlite3.Connection]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=5000")
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA foreign_keys=ON")
            self._migrate(db)
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def _migrate(db: sqlite3.Connection) -> None:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > DB_VERSION:
            raise RuntimeError(f"StormProb database version {version} is newer than this reader")
        if version == DB_VERSION:
            # Version 1 has not shipped yet, so these additive indexes remain
            # in v1. Install them on development DBs created before this fix
            # without replaying the complete table schema on every writer.
            db.executescript(_PROJECTION_INDEX_SQL)
            db.commit()
            return
        db.executescript(_SCHEMA_SQL)
        db.executescript(_PROJECTION_INDEX_SQL)
        db.execute(f"PRAGMA user_version={DB_VERSION}")
        db.commit()

    def integrity_check(self) -> None:
        with self.reader() as db:
            result = db.execute("PRAGMA integrity_check").fetchone()[0]
            if result != "ok":
                raise RuntimeError(f"StormProb integrity check: {result}")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise RuntimeError("StormProb foreign key violation")

    def prune_inactive_cells(self, before_analysis_time: Any) -> tuple[int, int, int, int]:
        """Remove inactive cells and orphaned cycle records before the cutoff.

        Observation child tables cascade from ``cell_observations``. Forecasts
        have a cycle-level foreign key instead, so they must be deleted first.
        Published cycle projections are scrubbed of pruned IDs; old cycle rows
        are deleted when no observations or forecasts still depend on them.
        Freed pages are returned to the filesystem with ``VACUUM`` so stale
        cells do not keep growing the database file on disk.
        """
        cutoff = normalize_time(before_analysis_time)
        inactive_cells = """SELECT cell_id FROM cell_observations
            GROUP BY cell_id HAVING MAX(analysis_time) < ?"""
        with self.writer() as db:
            inactive_ids = {
                str(row[0])
                for row in db.execute(inactive_cells, (cutoff,)).fetchall()
            }
            projections_removed = 0
            if inactive_ids:
                projections_removed = _scrub_cycle_projections(db, inactive_ids)

            forecast_cursor = db.execute(
                f"DELETE FROM forecasts WHERE cell_id IN ({inactive_cells})", (cutoff,)
            )
            observation_cursor = db.execute(
                f"DELETE FROM cell_observations WHERE cell_id IN ({inactive_cells})", (cutoff,)
            )
            cycle_cursor = db.execute("""DELETE FROM cycles
                WHERE analysis_time < ? AND projection_state IN ('published','none')
                AND NOT EXISTS (
                    SELECT 1 FROM cell_observations o WHERE o.cycle_id=cycles.cycle_id
                )
                AND NOT EXISTS (
                    SELECT 1 FROM forecasts f WHERE f.cycle_id=cycles.cycle_id
                )
                AND (projection_json IS NULL OR projection_json='[]')""", (cutoff,))
            result = (
                forecast_cursor.rowcount,
                observation_cursor.rowcount,
                projections_removed,
                cycle_cursor.rowcount,
            )
        # Deleted pages are reused by later cycles. VACUUM is an explicit
        # maintenance operation, not latency-sensitive per-scan work.
        return result

    def vacuum(self) -> None:
        """Rebuild the database file to return freed pages to the filesystem."""
        if not self.path.exists():
            return
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute("PRAGMA busy_timeout=30000")
            db.execute("VACUUM")
            db.commit()
        finally:
            db.close()

    @staticmethod
    def _upsert_cycle_row(db: sqlite3.Connection, cycle_id: str, moment: str,
                         source_manifest: Any, projection_hash: str | None,
                         projection_cells: list[dict] | None,
                         projection_path: Path | str | None, now: str) -> None:
        db.execute("""INSERT INTO cycles VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(cycle_id) DO UPDATE SET analysis_time=excluded.analysis_time,
            source_manifest_json=excluded.source_manifest_json,state=excluded.state,
            projection_hash=excluded.projection_hash,projection_json=excluded.projection_json,
            projection_path=excluded.projection_path,
            projection_state=excluded.projection_state,
            committed_at=excluded.committed_at""",
            (cycle_id, moment, _json(source_manifest), "inputs-committed",
             projection_hash,
             _json(clean_projection(projection_cells)) if projection_cells is not None else None,
             str(projection_path) if projection_path is not None else None,
             "pending" if projection_path is not None else "none", now))

    def _commit_cell_rows(self, db: sqlite3.Connection, cycle_id: str, cells: list[dict],
                          *, forecast_policy: str, write_pending_forecasts: bool) -> int:
        count = 0
        for cell in cells:
            if not isinstance(cell, dict) or cell.get("id") is None or not cell.get("timestamp"):
                continue
            record = (cell.get("stormprob") or {}).get("observation")
            if not isinstance(record, dict):
                record = build_observation_record(cell, analysis_time=cell["timestamp"])
            if forecast_policy == "invalidate":
                db.execute("""DELETE FROM forecasts WHERE cell_id=? AND analysis_time=?
                    AND model_version<>?""", (str(cell["id"]), normalize_time(record["analysis_time"]),
                                             PENDING_MODEL_VERSION))
            self._upsert_observation(db, cell, record, cycle_id,
                                     write_pending_forecasts=write_pending_forecasts)
            count += 1
        return count

    @staticmethod
    def _validated_forecasts(cells: list[dict], forecasts: list[dict]) -> list[dict]:
        """Normalize forecasts and verify each belongs to a complete lead group."""
        forecasts = _normalize_forecasts(forecasts)
        expected = {(str(cell["id"]), normalize_time(cell["timestamp"])) for cell in cells
                    if isinstance(cell, dict) and cell.get("id") is not None
                    and cell.get("timestamp")}
        groups: dict[tuple[str, str, str], set[int]] = {}
        for forecast in forecasts:
            forecast_key = _forecast_key(forecast)
            key = forecast_key[:2]
            if key not in expected:
                raise ValueError(
                    "forecast does not belong to committed cycle: "
                    f"cell_id={key[0]!r}, analysis_time={key[1]!r}"
                )
            group = forecast_key[:3]
            leads = groups.setdefault(group, set())
            leads.add(forecast_key[3])
        for group, leads in groups.items():
            missing = sorted(set(LEADS) - leads)
            unexpected = sorted(leads - set(LEADS))
            if missing or unexpected:
                raise ValueError(
                    "incomplete model forecast group "
                    f"cell_id={group[0]!r}, analysis_time={group[1]!r}, "
                    f"model_version={group[2]!r}; missing_leads={missing}; "
                    f"unexpected_leads={unexpected}"
                )
        return forecasts

    def commit_cycle(self, cycle_id: str, analysis_time: Any, cells: list[dict],
                     source_manifest: Any = None, projection_hash: str | None = None,
                     projection_cells: list[dict] | None = None,
                     projection_path: Path | str | None = None,
                     forecast_policy: str = "invalidate",
                     forecasts: list[dict] | None = None,
                     write_pending_forecasts: bool = True) -> int:
        """Atomically upsert one cycle and all its current input/status rows."""
        if forecast_policy not in ("invalidate", "preserve"):
            raise ValueError("forecast_policy must be invalidate or preserve")
        moment = normalize_time(analysis_time)
        now = datetime.now(timezone.utc).isoformat()
        with self.writer() as db:
            self._upsert_cycle_row(
                db, str(cycle_id), moment, source_manifest, projection_hash,
                projection_cells, projection_path, now)
            count = self._commit_cell_rows(
                db, str(cycle_id), cells, forecast_policy=forecast_policy,
                write_pending_forecasts=write_pending_forecasts)
            if forecasts:
                for forecast in self._validated_forecasts(cells, forecasts):
                    self._upsert_forecast(db, str(cycle_id), forecast)
            return count

    @staticmethod
    def _upsert_forecast(db: sqlite3.Connection, cycle_id: str, forecast: dict) -> None:
        lead = int(forecast["lead_minutes"])
        if lead not in LEADS:
            raise ValueError("unsupported forecast lead")
        model = str(forecast["model_version"])
        if not model or model == PENDING_MODEL_VERSION:
            raise ValueError("forecast needs a deployed model version")
        status = str(forecast["status"])
        if status not in ("ok", "no-polygon", "skipped", "error"):
            raise ValueError("invalid forecast status")
        east = forecast.get("east_km")
        north = forecast.get("north_km")
        threshold = forecast.get("probability_threshold")
        for value in (east, north, threshold):
            if value is not None and not math.isfinite(float(value)):
                raise ValueError("non-finite forecast number")
        if status == "ok" and (east is None or north is None or forecast.get("polygon") is None):
            raise ValueError("successful forecast requires displacement and polygon")
        db.execute("""INSERT INTO forecasts
            (cell_id,analysis_time,lead_minutes,model_version,radial_checkpoint_id,
             motion_checkpoint_id,cycle_id,status,reason,
             east_km,north_km,centroid_json,polygon_json,probability_threshold,metadata_json)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(cell_id,analysis_time,lead_minutes,model_version) DO UPDATE SET
            radial_checkpoint_id=excluded.radial_checkpoint_id,
            motion_checkpoint_id=excluded.motion_checkpoint_id,
            cycle_id=excluded.cycle_id,status=excluded.status,reason=excluded.reason,
            east_km=excluded.east_km,north_km=excluded.north_km,
            centroid_json=excluded.centroid_json,polygon_json=excluded.polygon_json,
            probability_threshold=excluded.probability_threshold,
            metadata_json=excluded.metadata_json""",
            (str(forecast["cell_id"]), normalize_time(forecast["analysis_time"]), lead, model,
             forecast.get("radial_checkpoint_id"), forecast.get("motion_checkpoint_id"),
             cycle_id, status, forecast.get("reason"), east, north,
             _json(forecast.get("predicted_centroid")), _json(forecast.get("polygon")),
             threshold, _json(forecast.get("metadata", {}))))

    @staticmethod
    def _upsert_observation(db: sqlite3.Connection, cell: dict, record: dict, cycle_id: str,
                            *, write_pending_forecasts: bool = True) -> None:
        cell_id = str(cell["id"])
        moment = normalize_time(record["analysis_time"])
        schema = record["schema_version"]
        values = _finite_vector(record["current_features_raw"], N_CURRENT)
        radii = _finite_vector(record["radial_profile"], N_RAYS)
        area = float(record.get("radial_area_km2") or 0)
        log_area = record.get("radial_log_area")
        if log_area is not None and not math.isfinite(float(log_area)):
            raise ValueError("non-finite radial log area")
        if not math.isfinite(area):
            raise ValueError("non-finite radial area")
        projection = dict(cell)
        projection.pop("stormprob", None)
        projection = clean_projection(projection)
        key = (cell_id, moment, schema)
        db.execute("""INSERT INTO cell_observations VALUES(?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(cell_id,analysis_time,feature_schema_version) DO UPDATE SET
            cycle_id=excluded.cycle_id,lineage_json=excluded.lineage_json,
            centroid_json=excluded.centroid_json,polygon_json=excluded.polygon_json,
            geometry_status=excluded.geometry_status,inference_ready=excluded.inference_ready,
            reasons_json=excluded.reasons_json,legacy_projection_json=excluded.legacy_projection_json""",
            (*key, cycle_id, _json(record.get("lineage", {})), _json(record.get("centroid")),
             _json(record.get("polygon")), record.get("geometry_status", "skipped"),
             int(bool(record.get("inference_ready"))), _json(record.get("reasons", [])),
             _json(projection)))
        db.execute("""INSERT INTO feature_values VALUES(?,?,?,?,?,?,?,?,?)
            ON CONFLICT(cell_id,analysis_time,feature_schema_version) DO UPDATE SET
            order_checksum=excluded.order_checksum,values_f32=excluded.values_f32,
            raw_values_json=excluded.raw_values_json,units_json=excluded.units_json,
            quality_json=excluded.quality_json,source_times_json=excluded.source_times_json""",
            (*key, record.get("feature_order_checksum", feature_order_checksum()), values,
             _json(record.get("raw_values", {})), _json(record.get("units", {})),
             _json(record.get("quality", {})), _json(record.get("source_times", {}))))
        db.execute("""INSERT INTO radial_profiles VALUES(?,?,?,?,?,?)
            ON CONFLICT(cell_id,analysis_time,feature_schema_version) DO UPDATE SET
            radii_f32=excluded.radii_f32,log_area=excluded.log_area,area_km2=excluded.area_km2""",
            (*key, radii, log_area, area))
        # The actual models arrive in Phase 3/4. Record explicit status for all
        # four leads, so no committed input cycle appears to contain predictions.
        for lead in (LEADS if write_pending_forecasts else ()):
            db.execute("""INSERT INTO forecasts
                (cell_id,analysis_time,lead_minutes,model_version,cycle_id,status,reason,metadata_json)
                VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(cell_id,analysis_time,lead_minutes,model_version)
                DO UPDATE SET cycle_id=excluded.cycle_id,status=excluded.status,
                reason=excluded.reason,metadata_json=excluded.metadata_json""",
                (cell_id, moment, lead, PENDING_MODEL_VERSION, cycle_id,
                 "not-computed" if record.get("inference_ready") else "skipped",
                 "model-not-deployed" if record.get("inference_ready") else "input-not-ready",
                 _json({"phase": 2})))

    def feature_history(self, cell_id: Any, limit: int | None = None,
                        before: Any | None = None,
                        through: Any | None = None) -> list[dict]:
        limit = HISTORY_STEPS if limit is None else limit
        if limit < 1:
            return []
        if before is not None and through is not None:
            raise ValueError("choose before or through")
        clause = "AND o.analysis_time < ?" if before is not None else (
            "AND o.analysis_time <= ?" if through is not None else "")
        params = [str(cell_id), SCHEMA_VERSION]
        if before is not None or through is not None:
            params.append(normalize_time(before if before is not None else through))
        params.append(limit)
        with self.reader() as db:
            rows = db.execute(f"""SELECT o.*,f.*,r.radii_f32,r.log_area,r.area_km2
                FROM cell_observations o JOIN feature_values f USING(cell_id,analysis_time,feature_schema_version)
                JOIN radial_profiles r USING(cell_id,analysis_time,feature_schema_version)
                JOIN cycles c ON c.cycle_id=o.cycle_id
                WHERE o.cell_id=? AND o.feature_schema_version=?
                AND c.state IN ('inputs-committed','legacy-imported')
                {clause} ORDER BY o.analysis_time DESC LIMIT ?""", params).fetchall()
        if any(row["order_checksum"] != feature_order_checksum() for row in rows):
            raise RuntimeError("StormProb feature order checksum mismatch")
        return [{"cell_id": row["cell_id"], "analysis_time": row["analysis_time"],
                 "centroid": fastjson.loads(row["centroid_json"]),
                 "polygon": fastjson.loads(row["polygon_json"]),
                 "lineage": fastjson.loads(row["lineage_json"]),
                 "geometry_status": row["geometry_status"],
                 "inference_ready": bool(row["inference_ready"]),
                 "feature_schema_version": row["feature_schema_version"],
                 "order_checksum": row["order_checksum"],
                 "features": _unpack(row["values_f32"], N_CURRENT),
                 "raw_values": fastjson.loads(row["raw_values_json"]),
                 "units": fastjson.loads(row["units_json"]),
                 "quality": fastjson.loads(row["quality_json"]),
                 "source_times": fastjson.loads(row["source_times_json"]),
                 "radial_profile": _unpack(row["radii_f32"], N_RAYS),
                 "radial_log_area": row["log_area"]} for row in rows]

    def model_inputs(self, cell_id: Any, *, through: Any | None = None,
                     history_rows: list[dict] | None = None) -> dict:
        """Build 30-step tensors only from committed database feature rows.

        ``history_rows`` lets a per-cycle caller pass the exact result of
        ``feature_history(cell_id, limit=FULL_HISTORY_LIMIT, through=through)``
        it already holds instead of querying it again.
        """
        from .features import HISTORY_STEPS, N_TRAJECTORY
        from .tracks import trajectory_vector_for_index

        if history_rows is None:
            history_rows = self.feature_history(cell_id, limit=FULL_HISTORY_LIMIT,
                                                through=through)
        # Derive trajectory/age from the complete committed track, then retain
        # the last 30 rows. Truncating first would reset storm age at row 31.
        history = list(reversed(history_rows))
        # Predicted continuity rows remain in the database for tracking, but
        # are not measured observations and have no model geometry/centroid.
        history = [row for row in history
                   if row.get("lineage", {}).get("tracking_mode") != "predicted"]
        if not history:
            raise ValueError(f"no committed features for cell {cell_id}")
        centroids = [row["centroid"] for row in history]
        times = [datetime.fromisoformat(row["analysis_time"]).timestamp() for row in history]
        # Each trajectory row is computed from the full track prefix, so only
        # the retained rows need one. The skipped prefix still gets the
        # monotonic-time check trajectory_vector_for_index would apply to it.
        start = max(0, len(history) - HISTORY_STEPS)
        for index in range(1, start + 1):
            if times[index] - times[index - 1] <= 0.0:
                raise ValueError("Track timestamps must increase monotonically.")
        trajectory = [trajectory_vector_for_index(centroids[: index + 1], times[: index + 1],
                                                  HISTORY_STEPS)
                      for index in range(start, len(history))]
        vectors = []
        for index in range(start, len(history)):
            vector = list(history[index]["features"])
            vector[-2] = times[index] - times[0]
            vector[-1] = float(min(index + 1, HISTORY_STEPS))
            vectors.append(vector)
        history = history[start:]
        pad = HISTORY_STEPS - len(history)
        valid_radial = [row["radial_log_area"] is not None and row["geometry_status"] == "ok"
                        for row in history]
        return {
            "current": vectors[-1],
            "history_mask": [False] * pad + [True] * len(history),
            "trajectory_sequence": [[0.0] * N_TRAJECTORY for _ in range(pad)] + trajectory,
            "trajectory_mask": [False] * pad + [True] * len(history),
            "radial_history": [[0.0] * N_RAYS for _ in range(pad)] +
                              [row["radial_profile"] if valid else [0.0] * N_RAYS
                               for row, valid in zip(history, valid_radial)],
            "radial_statistics_history": [[0.0] for _ in range(pad)] +
                                         [[row["radial_log_area"]] if valid else [0.0]
                                          for row, valid in zip(history, valid_radial)],
            "radial_history_mask": [False] * pad + valid_radial,
        }

    def legacy_history(self, cell_id: Any, limit: int | None = None,
                       before: Any | None = None,
                       through: Any | None = None) -> list[dict]:
        """Read-only legacy-shaped projection, oldest first."""
        if before is not None and through is not None:
            raise ValueError("choose before or through")
        clause = "AND o.analysis_time < ?" if before is not None else (
            "AND o.analysis_time <= ?" if through is not None else "")
        params: list[Any] = [str(cell_id)]
        if before is not None or through is not None:
            params.append(normalize_time(before if before is not None else through))
        params.append(limit if limit is not None else FULL_HISTORY_LIMIT)
        with self.reader() as db:
            rows = db.execute(f"""SELECT o.legacy_projection_json FROM cell_observations o
                JOIN cycles c ON c.cycle_id=o.cycle_id
                WHERE o.cell_id=? AND c.state IN ('inputs-committed','legacy-imported') {clause}
                ORDER BY o.analysis_time DESC LIMIT ?""", params).fetchall()
        return [fastjson.loads(row[0]) for row in reversed(rows)]

    def legacy_histories(self, cell_ids: list[Any]) -> dict[str, list[dict]]:
        """Read full compatibility histories for touched cells in one snapshot."""
        ids = list(dict.fromkeys(str(cell_id) for cell_id in cell_ids))
        histories: dict[str, list[dict]] = {cell_id: [] for cell_id in ids}
        if not ids:
            return histories
        with self.reader() as db:
            for start in range(0, len(ids), 500):
                batch = ids[start:start + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(f"""SELECT o.cell_id,o.legacy_projection_json
                    FROM cell_observations o JOIN cycles c ON c.cycle_id=o.cycle_id
                    WHERE o.cell_id IN ({placeholders})
                    AND c.state IN ('inputs-committed','legacy-imported')
                    ORDER BY o.cell_id,o.analysis_time DESC""", batch)
                for row in rows:
                    history = histories[row["cell_id"]]
                    if len(history) < FULL_HISTORY_LIMIT:  # Match legacy_history's default limit.
                        history.append(fastjson.loads(row["legacy_projection_json"]))
        for history in histories.values():
            history.reverse()
        return histories

    def latest_cycle_before(self, analysis_time: Any) -> list[dict]:
        with self.reader() as db:
            row = db.execute("""SELECT cycle_id,projection_json FROM cycles WHERE analysis_time < ?
                AND state='inputs-committed' AND projection_state='published'
                ORDER BY analysis_time DESC LIMIT 1""",
                (normalize_time(analysis_time),)).fetchone()
            if row is None:
                return []
            if row["projection_json"] is not None:
                return fastjson.loads(row["projection_json"])
            rows = db.execute("""SELECT legacy_projection_json FROM cell_observations
                WHERE cycle_id=? ORDER BY cell_id""", (row[0],)).fetchall()
        return [fastjson.loads(item[0]) for item in rows]

    def cycle_projection_hash(self, cycle_id: str) -> str | None:
        with self.reader() as db:
            row = db.execute("SELECT projection_hash FROM cycles WHERE cycle_id=?", (str(cycle_id),)).fetchone()
        return row[0] if row else None

    def index_projection(self, *, include_pending: bool = False) -> tuple[list[str], dict[str, float]]:
        """Committed paths/IDs for the derived legacy API indexes."""
        projection_states = ("published", "pending") if include_pending else ("published",)
        placeholders = ",".join("?" for _ in projection_states)
        with self.reader() as db:
            cycles = db.execute(f"""SELECT projection_path FROM cycles WHERE
                state='inputs-committed' AND projection_state IN ({placeholders})
                AND projection_path IS NOT NULL""", projection_states).fetchall()
            cells = db.execute(f"""WITH published_cycles AS MATERIALIZED (
                    SELECT cycle_id,committed_at
                    FROM cycles INDEXED BY cycles_published
                    WHERE state='inputs-committed' AND projection_state IN ({placeholders})
                )
                SELECT o.cell_id,MAX(c.committed_at) AS committed_at
                FROM published_cycles c
                JOIN cell_observations o INDEXED BY observations_cycle_cell
                    ON o.cycle_id=c.cycle_id
                GROUP BY o.cell_id""", projection_states).fetchall()
        timestamps = []
        for row in cycles:
            path = Path(row[0])
            if path.exists() and path.stem.startswith("stormcells_"):
                timestamps.append(path.stem.removeprefix("stormcells_"))
        cell_dir = self.path.parent.parent / "cells"
        ids = {row["cell_id"]: datetime.fromisoformat(row["committed_at"]).timestamp()
               for row in cells if (cell_dir / f"{row['cell_id']}.json").exists()}
        return sorted(set(timestamps)), ids

    @staticmethod
    def _write_recovered_snapshot(target: Path, cycle_id: str, cells: list,
                                  saver) -> bool:
        """Write the snapshot only when the existing file is absent or differs."""
        from util.atomic import atomic_write_json

        if target.exists():
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
                if (isinstance(existing, dict)
                        and existing.get("latest_timestamp") == cycle_id
                        and existing.get("features") == cells):
                    return False
            except (OSError, ValueError, UnicodeError):
                pass
        atomic_write_json(target, saver.create_json_structure(cycle_id, cells))
        return True

    @staticmethod
    def _write_missing_history(target: Path, expected: list[dict]) -> bool:
        """Repair a history file unless it is invalid or already correct."""
        from util.atomic import atomic_write_json

        if target.exists():
            try:
                existing = json.loads(target.read_text(encoding="utf-8"))
            except (OSError, ValueError, UnicodeError):
                # Invalid preexisting history is intentionally preserved by
                # normal publication and must stay untouched on recovery.
                return False
            if not isinstance(existing, list) or existing == expected:
                return False
        if not expected:
            return False
        atomic_write_json(target, expected)
        return True

    def recover_projections(self) -> list[Path]:
        """Republish missing compatibility files from committed cycle rows.

        This handles a crash after the SQLite commit but before the CTAM JSON
        journal was prepared. Existing JSON is left for journal recovery.
        """
        if not self.path.exists():
            return []
        from EdgeWARN.ctam.publication import CTAMPublicationCoordinator
        from EdgeWARN.process.detect.tools.save import CellDataSaver

        journal = self.path.parent.parent / "ctam" / "transactions"
        recovered_journals = CTAMPublicationCoordinator(journal).recover()
        with self.reader() as db:
            rows = db.execute("""SELECT cycle_id,projection_json,projection_path FROM cycles
                WHERE state='inputs-committed' AND projection_state='pending'
                AND projection_json IS NOT NULL
                AND projection_path IS NOT NULL ORDER BY analysis_time""").fetchall()
        restored: list[Path] = list(recovered_journals)
        touched_ids: set[str] = set()
        stormcell_dir = self.path.parent.parent / "stormcells"
        cell_dir = self.path.parent.parent / "cells"
        saver = CellDataSaver(None, None, None, None, None, None)
        for row in rows:
            target = Path(row["projection_path"])
            if not target.resolve().is_relative_to(stormcell_dir.resolve()):
                raise ValueError(f"projection path escapes runtime stormcell directory: {target}")
            cells = json.loads(row["projection_json"])
            if self._write_recovered_snapshot(target, row["cycle_id"], cells, saver):
                restored.append(target)
            for cell in cells:
                if isinstance(cell, dict) and cell.get("id") is not None and cell.get("timestamp"):
                    touched_ids.add(str(cell["id"]))
        for cell_id in touched_ids:
            target = cell_dir / f"{cell_id}.json"
            if not target.resolve().is_relative_to(cell_dir.resolve()):
                raise ValueError(f"cell history path escapes runtime cell directory: {target}")
            if self._write_missing_history(target, self.legacy_history(cell_id)):
                restored.append(target)
        return restored

    def pending_projection_cycles(self) -> list[str]:
        if not self.path.exists():
            return []
        with self.reader() as db:
            rows = db.execute("""SELECT cycle_id FROM cycles WHERE
                state='inputs-committed' AND projection_state='pending'""").fetchall()
        return [row[0] for row in rows]

    def mark_projection_published(self, cycle_id: str) -> None:
        with self.writer() as db:
            row = db.execute("SELECT projection_path FROM cycles WHERE cycle_id=?",
                             (str(cycle_id),)).fetchone()
            if row is None or row[0] is None or not Path(row[0]).exists():
                raise RuntimeError("cannot mark missing projection published")
            db.execute("UPDATE cycles SET projection_state='published' WHERE cycle_id=?",
                       (str(cycle_id),))

    def import_legacy_file(self, path: Path | str) -> dict:
        """Resumable one-file migration with hash verification and no overwrites.

        Reimporting identical bytes is a no-op. Changed source bytes are an
        error requiring operator review, not a silent rewrite of old features.
        """
        path = Path(path)
        content = path.read_bytes()
        digest = hashlib.sha256(content).hexdigest()
        payload = json.loads(content)
        entries = payload.get("features", []) if isinstance(payload, dict) else payload
        if not isinstance(entries, list):
            raise ValueError(f"invalid legacy array: {path}")
        with self.writer() as db:
            prior = db.execute("SELECT sha256,entry_count,imported_count FROM legacy_sources WHERE path=?",
                               (str(path),)).fetchone()
            if prior:
                if prior[0] != digest or prior[1] != len(entries):
                    raise ValueError(f"legacy source changed after import: {path}")
                return {"path": str(path), "entries": prior[1], "imported": prior[2], "sha256": digest, "skipped": True}
            valid = [cell for cell in entries if isinstance(cell, dict) and cell.get("id") is not None
                     and (cell.get("timestamp") or (cell.get("properties") or {}).get("timestamp"))]
            invalid = len(entries) - len(valid)
            if invalid:
                raise ValueError(f"{path}: {invalid} entries lack identity/timestamp")
            cycle_id = "legacy:" + digest
            fallback_time = valid[0].get("timestamp") if valid else "1970-01-01T00:00:00Z"
            db.execute("INSERT INTO cycles VALUES(?,?,?,?,?,?,?,?,?)",
                       (cycle_id, normalize_time(fallback_time), _json({"legacy_path": str(path), "sha256": digest}),
                        "legacy-imported", None, None, None, "none",
                        datetime.now(timezone.utc).isoformat()))
            imported = 0
            for cell in valid:
                item = dict(cell)
                item["timestamp"] = item.get("timestamp") or item["properties"]["timestamp"]
                record = build_observation_record(item, analysis_time=item["timestamp"])
                # Missing backfill fields remain marked missing by the Phase 1
                # extractor; no synthetic weather values are introduced.
                self._upsert_observation(db, item, record, cycle_id)
                imported += 1
            db.execute("INSERT INTO legacy_sources VALUES(?,?,?,?,?)",
                       (str(path), digest, len(entries), imported, datetime.now(timezone.utc).isoformat()))
            return {"path": str(path), "entries": len(entries), "imported": imported,
                    "sha256": digest, "skipped": False}


__all__ = ["StormProbRepository", "database_path", "stormprob_fields_dir", "field_path",
           "LEADS", "PENDING_MODEL_VERSION", "normalize_time", "clean_projection",
           "clean_public_projection"]
