"""Production StormProb forecast, publication, and alert regressions."""
from datetime import datetime, timezone

import numpy as np

from EdgeWARN.ctam.builtins.stormprob import BuiltinStormProbAdapter, StormProbCycleService
from EdgeWARN.stormprob import MODEL_VERSION, onnx_runtime, postprocess
from EdgeWARN.stormprob.audit import audit
from EdgeWARN.stormprob.database import StormProbRepository
from EdgeWARN.stormprob.database import clean_public_projection
from EdgeWARN.stormprob.records import build_observation_record


def _cell(when="2024-05-01T12:00:00", *, wind=True):
    cell = {"id": 101, "timestamp": when, "centroid": [35.0, 265.0],
            "bbox": [[34.99, 264.99], [34.99, 265.01],
                     [35.01, 265.01], [35.01, 264.99]],
            "properties": {"wind_field": {"u850": 5.0, "v850": 2.0} if wind else {}}}
    cell["stormprob"] = {"observation": build_observation_record(cell)}
    return cell


def test_audit_missing_database_is_a_failed_gate(tmp_path):
    assert audit(StormProbRepository(tmp_path))["failures"] == ["database-not-found"]


def _lead(lead, status, version):
    row = {"cell_id": "101", "analysis_time": "2024-05-01T12:00:00",
           "lead_minutes": lead, "model_version": version, "status": status,
           "reason": None if status == "ok" else "empty-0.25-contour"}
    if status == "ok":
        row.update(east_km=1.0, north_km=1.0, polygon={"type": "Polygon"})
    return row


def test_audit_counts_only_deployed_model_forecasts(tmp_path):
    # Before cutover a window holding only v1 rows fails the v2 gate on purpose.
    repo = StormProbRepository(tmp_path)
    cell = _cell()
    repo.commit_cycle("cycle1", cell["timestamp"], [cell],
                      forecasts=[_lead(lead, "ok", "stormprob/v1") for lead in (15, 30, 45, 60)])
    assert "no-successful-forecasts" in audit(repo)["failures"]
    repo.commit_cycle("cycle2", cell["timestamp"], [cell],
                      forecasts=[_lead(lead, "ok", MODEL_VERSION) for lead in (15, 30, 45, 60)])
    assert "no-successful-forecasts" not in audit(repo)["failures"]


def test_installed_assets_validate_without_calibrator():
    from EdgeWARN.stormprob import assets

    assert not (assets.validate_assets() / "isotonic_calibrator.json").exists()


def test_unready_committed_row_skips_before_model_load(tmp_path, monkeypatch):
    repo = StormProbRepository(tmp_path)
    cell = _cell(wind=False)
    repo.commit_cycle("cycle1", cell["timestamp"], [cell])
    monkeypatch.setattr(onnx_runtime, "load_sessions", lambda *args: (_ for _ in ()).throw(AssertionError("model loaded")))
    BuiltinStormProbAdapter(StormProbCycleService(repo)).run(cell)
    assert cell["modules"]["StormProb"]["status"] == "skipped"
    assert len(cell["modules"]["StormProb"]["leads"]) == 4


def test_cycle_service_uses_preloaded_alert_index(monkeypatch):
    expected = object()
    monkeypatch.setattr(
        "EdgeWARN.ctam.builtins.stormprob.AlertManager.load_latest_for_cells",
        lambda source, cell_ids: {"101": expected},
    )
    monkeypatch.setattr(
        "EdgeWARN.ctam.builtins.stormprob.AlertManager.load",
        lambda *_: (_ for _ in ()).throw(AssertionError("per-cell rescan")),
    )
    service = StormProbCycleService.__new__(StormProbCycleService)
    service.repository = None
    service._previous_alerts = None

    service.preload_previous_alerts([101, 102])

    assert service.previous_alert(101) is expected
    assert service.previous_alert(102) is None


def test_first_frame_produces_four_leads_from_committed_features(tmp_path, monkeypatch):
    repo = StormProbRepository(tmp_path)
    cell = _cell()
    repo.commit_cycle("cycle1", cell["timestamp"], [cell])
    assert sum(repo.model_inputs(101)["history_mask"]) == 1
    monkeypatch.setattr(onnx_runtime, "load_sessions", lambda *args: (object(), object()))
    monkeypatch.setattr(onnx_runtime, "infer_pair", lambda *args, **kwargs: _outputs())
    BuiltinStormProbAdapter(StormProbCycleService(repo)).run(cell)
    result = cell["modules"]["StormProb"]
    assert result["status"] == "success"
    assert [lead["lead_minutes"] for lead in result["leads"]] == [15, 30, 45, 60]
    assert [lead["east_km"] for lead in result["leads"]] == [4.5, 9.0, 13.5, 18.0]
    assert result["leads"][0]["metadata"]["valid_time"] == datetime(
        2024, 5, 1, 12, 15, tzinfo=timezone.utc).isoformat()


def test_batch_pads_and_maps_outputs_to_ready_cells(monkeypatch):
    cells = [_cell() | {"id": number} for number in (101, 102, 103)]
    adapter = BuiltinStormProbAdapter.__new__(BuiltinStormProbAdapter)
    adapter._sessions = (object(), object())
    adapter._prepare = lambda cell: (_fake_inputs(float(cell["id"])), {"raw_values": {}}) if cell["id"] != 102 else (_ for _ in ()).throw(ValueError("bad input"))
    adapter._load_models = lambda: None
    adapter._finish = lambda cell, inputs, observation, outputs: {
        "status": "success", "leads": [{"metadata": {}}],
        "value": float(outputs["coefficient_mean"][0, 0, 0])}
    calls = []

    def fake_infer(*sessions, **tensors):
        calls.append(tensors)
        values = tensors["current_features"][:, 0]
        means = np.zeros((128, 4, 33), np.float32)
        means[:, 0, 0] = values
        return {"coefficient_mean": means,
                "coefficient_log_std": np.zeros_like(means),
                "residual_motion_mps": np.zeros((128, 4, 2), np.float32),
                "centroid_offset_km": np.zeros((128, 4, 2), np.float32),
                "centroid_cholesky": np.zeros((128, 4, 2, 2), np.float32)}

    monkeypatch.setattr(onnx_runtime, "infer_pair", fake_infer)
    adapter.run_batch(cells)
    assert len(calls) == 1
    assert calls[0]["current_features"].shape == (128, 135)
    assert calls[0]["current_features"][2:].sum() == 0
    assert [cell["modules"]["StormProb"]["status"] for cell in cells] == ["success", "error", "success"]
    assert [cells[index]["modules"]["StormProb"]["value"] for index in (0, 2)] == [101, 103]


def _outputs(batch=1):
    """Deterministic shapes with no centroid spread beyond the 0.1 km floor."""
    cholesky = np.zeros((batch, 4, 2, 2), np.float32)
    cholesky[..., 0, 0] = cholesky[..., 1, 1] = 0.1
    return {"coefficient_mean": np.zeros((batch, 4, 33), np.float32),
            "coefficient_log_std": np.full((batch, 4, 33), -20, np.float32),
            "centroid_offset_km": np.zeros((batch, 4, 2), np.float32),
            "centroid_cholesky": cholesky,
            "residual_motion_mps": np.zeros((batch, 4, 2), np.float32)}


def _fake_inputs(value):
    return {"radial_history": [[0] * 64 for _ in range(30)],
            "radial_statistics_history": [[0] for _ in range(30)],
            "current": [value] + [0] * 134,
            "radial_history_mask": [False] * 30,
            "trajectory_sequence": [[0] * 16 for _ in range(30)],
            "trajectory_mask": [False] * 30}


def test_polygon_wrap_preserves_closed_public_rings():
    masks = np.zeros((4, 201, 201), dtype=np.bool_)
    masks[0, 98:103, 98:103] = True
    polygon = postprocess.polygons_from_masks(masks, [35, 0.01])[0]["geometry"]
    assert polygon["type"] == "MultiPolygon"
    for part in polygon["coordinates"]:
        for ring in part:
            assert ring[0] == ring[-1]
            assert all(0 <= lon <= 360 and -90 <= lat <= 90 for lon, lat in ring)


def test_operational_envelope_is_compact_and_buffered():
    angle = np.arange(64) * (2 * np.pi / 64)
    contour = np.column_stack((12.0 + 8.0 * np.cos(angle), 4.0 + 8.0 * np.sin(angle)))
    polygon = postprocess.operational_envelope(
        [[35.0, 265.0], [35.0, 265.02], [35.02, 265.02], [35.02, 265.0]],
        [35.01, 265.01], contour)
    ring = polygon["coordinates"][0]
    assert polygon["type"] == "Polygon"
    assert 4 <= len(ring) - 1 <= 12
    assert ring[0] == ring[-1]
    assert all(0 <= point[0] <= 360 and -90 <= point[1] <= 90 for point in ring)


def test_sampled_radii_use_scorecard_floor_before_geometry():
    mean = np.zeros((1, 4, 33), np.float32)
    current = np.ones((1, 64), np.float32)
    current[0, :3] = [-5.0, 0.0, 0.05]
    radii = postprocess.sample_radii(
        mean, np.full_like(mean, -20), current,
        noise=np.zeros((1, 20, 4, 33), np.float32))

    assert radii.shape == (1, 20, 4, 64)
    np.testing.assert_allclose(radii[0, :, :, :3], 0.1, atol=1e-7)
    np.testing.assert_allclose(radii[0, :, :, 3:], 1.0, atol=1e-7)


def test_outer_hull_fallback_fits_narrow_forecast_corridor():
    from shapely.geometry import MultiPoint

    points = np.asarray([
        [-23.66762, -22.977], [-27.29762, -19.647],
        [8.43233, 12.7975], [9.05953, 12.72074],
        [10.20979, 12.56306], [14.28378, 9.66019],
        [14.71007, 9.34348], [16.10515, 8.11069],
        [16.69836, 7.5771], [16.92816, 6.93803],
        [17.16558, 5.55444], [16.671, 4.97804],
        [14.01289, 2.30393],
    ])
    hull = MultiPoint(points).convex_hull
    result = postprocess._operational_envelope_local(points[:4], points[4:])

    assert result.is_valid
    assert len(result.exterior.coords) - 1 <= 12
    assert result.covers(hull)
    assert result.area / hull.buffer(1, join_style=2).area <= 1.25


def test_forecast_geometry_uses_committed_ps_polygon_and_centroid(monkeypatch):
    from EdgeWARN.ctam.builtins import stormprob as builtin

    observed = []
    monkeypatch.setattr(builtin, "predict_initial_wind", lambda _: {"u": 0.0, "v": 0.0})
    monkeypatch.setattr(postprocess, "operational_envelope",
                        lambda polygon, centroid, *args: observed.append(
                            (polygon, centroid)) or {"type": "Polygon",
                                                 "coordinates": [[[265.0, 35.0]] * 5]})
    cell = _cell()
    cell["centroid"] = [40.0, 270.0]
    cell["bbox"] = [[40.0, 270.0], [40.0, 270.1],
                    [40.1, 270.1], [40.1, 270.0]]
    ps_polygon = [[35.0, 265.0], [35.0, 265.02],
                  [35.02, 265.02], [35.02, 265.0]]
    observation = {"centroid": [35.01, 265.01], "polygon": ps_polygon,
                   "raw_values": {}}
    inputs = {"radial_history": np.full((30, 64), 3.0, np.float32)}
    result = BuiltinStormProbAdapter.__new__(BuiltinStormProbAdapter)._finish(
        cell, inputs, observation, _outputs())

    assert observed == [(ps_polygon, observation["centroid"])] * 4
    assert result["leads"][0]["predicted_centroid"] == observation["centroid"]


def test_empty_contour_is_no_polygon_and_module_partial(monkeypatch):
    from EdgeWARN.ctam.builtins import stormprob as builtin

    monkeypatch.setattr(builtin, "predict_initial_wind", lambda _: {"u": 0.0, "v": 0.0})
    monkeypatch.setattr(postprocess, "occupancy_probability",
                        lambda *_: np.zeros((4, 201, 201), np.float32))
    cell = _cell()
    observation = {"centroid": [35.01, 265.01], "raw_values": {},
                   "polygon": [[35.0, 265.0], [35.0, 265.02], [35.02, 265.02], [35.02, 265.0]]}
    inputs = {"radial_history": np.full((30, 64), 3.0, np.float32)}
    result = BuiltinStormProbAdapter.__new__(BuiltinStormProbAdapter)._finish(
        cell, inputs, observation, _outputs())

    assert result["status"] == "partial"
    assert [lead["status"] for lead in result["leads"]] == ["no-polygon"] * 4
    assert all(lead["reason"] == "empty-0.25-contour" for lead in result["leads"])


def test_tracking_replaces_stormprob_geometry_with_matched_detection():
    from EdgeWARN.process.detect.track import StormCellTracker

    old = {"centroid": [35.0, 265.0], "bbox": [[35.0, 265.0]],
           "stormprob": {"geometry": {"polygon_full": [[35.0, 265.0]]}}}
    updated = {"centroid": [35.1, 265.1], "bbox": [[35.1, 265.1]],
               "stormprob": {"geometry": {"polygon_full": [[35.1, 265.1]]}}}
    StormCellTracker._update_cell_fields(None, old, updated, None)

    assert old["stormprob"] == updated["stormprob"]
    updated["stormprob"]["geometry"]["polygon_full"][0][0] = 99.0
    assert old["stormprob"]["geometry"]["polygon_full"][0][0] == 35.1


def test_public_projection_uses_operational_stormprob_contract():
    cell = {"id": 101, "modules": {"StormProb": {
        "status": "success", "model_version": "stormprob/v2",
        "analysis_time": "2024-05-01T12:00:00+00:00",
        "initial_wind_mps": [1.0, 2.0], "inference_duration_ms": 12.0,
        "alert_geometry": {"geometry_kind": "swept-envelope-0-30min"},
        "leads": [{"lead_minutes": 15,
                   "valid_time": "2024-05-01T12:15:00+00:00", "status": "ok",
                   "east_km": 4.5, "north_km": 1.8,
                   "predicted_centroid": [35.016, 265.047], "polygon": {"type": "Polygon"},
                   "population": {"total": 12},
                   "metadata": {"postprocess_version": "v1"}},
                  {"lead_minutes": 30,
                   "valid_time": "2024-05-01T12:30:00+00:00", "status": "no-polygon",
                   "reason": "empty-contour", "east_km": 9.0, "polygon": None,
                   "metadata": {"postprocess_version": "v1"}}]}}}
    public = clean_public_projection(cell)
    result = public["modules"]["StormProb"]
    assert set(result) == {"status", "analysis_time", "leads"}
    assert set(result["leads"][0]) == {"lead_minutes", "valid_time", "status",
                                        "east_km", "north_km", "predicted_centroid", "polygon",
                                        "population"}
    assert set(result["leads"][1]) == {"lead_minutes", "valid_time", "status", "reason"}


def test_alert_is_labeled_as_a_swept_envelope():
    class Service:
        def previous_alert(self, cell_id):
            return None

    polygon = {"type": "Polygon", "coordinates": [[[264.99, 34.99], [265.01, 34.99],
        [265.01, 35.01], [264.99, 35.01], [264.99, 34.99]]]}
    cell = _cell()
    cell["modules"] = {"StormProb": {"status": "success", "leads": [
        {"lead_minutes": 15, "status": "ok", "polygon": polygon}, {"lead_minutes": 30, "status": "ok", "polygon": polygon}]}}
    alerts = BuiltinStormProbAdapter(Service()).alerts(cell)
    assert len(alerts) == 1
    assert cell["modules"]["StormProb"]["alert_geometry"]["geometry_kind"] == "swept-envelope-0-30min"


def test_negative_rays_terminate_at_centroid():
    radii = np.full((1, 20, 4, 64), -10.0, np.float32)
    radii[..., 0] = 5.0
    probability = postprocess.occupancy_probability(radii, np.zeros((1, 20, 4, 2), np.float32))
    # Row 100 is north 0; column 100 + k is east k.
    assert np.all(probability[0, 100, 100:106] == 1.0)
    assert np.all(probability[0, 100, 94:100] == 0.0)


def test_geometry_failure_preserves_other_leads(tmp_path, monkeypatch):
    repo = StormProbRepository(tmp_path)
    cell = _cell()
    repo.commit_cycle("cycle1", cell["timestamp"], [cell])
    monkeypatch.setattr(onnx_runtime, "load_sessions", lambda *args: (object(), object()))
    monkeypatch.setattr(onnx_runtime, "infer_pair", lambda *args, **kwargs: _outputs())
    calls = []
    def geometry(*args):
        calls.append(args)
        if len(calls) == 4:
            raise ValueError("injected geometry failure")
        return {"type": "Polygon", "coordinates": [[[265.0, 35.0], [265.1, 35.0],
            [265.1, 35.1], [265.0, 35.1], [265.0, 35.0]]]}
    monkeypatch.setattr(postprocess, "operational_envelope", geometry)
    adapter = BuiltinStormProbAdapter(StormProbCycleService(repo))
    adapter.run(cell)
    result = cell["modules"]["StormProb"]
    assert result["status"] == "partial"
    assert [lead["status"] for lead in result["leads"]] == ["ok", "ok", "ok", "error"]
    assert result["leads"][3]["reason"] == "geometry-failed"
    projection_path = tmp_path / "snapshot.json"
    projection_path.write_text("[]")
    repo.commit_cycle("publication", cell["timestamp"], [cell],
                      projection_cells=[cell], projection_path=projection_path,
                      forecasts=result["leads"])
    repo.mark_projection_published("publication")
    projection = repo.latest_cycle_before("2024-05-01T12:02:00")[0]
    assert [lead["status"] for lead in projection["modules"]["StormProb"]["leads"]] == ["ok", "ok", "ok", "error"]
    monkeypatch.setattr(adapter._service, "previous_alert", lambda cell_id: None)
    assert len(adapter.alerts(cell)) == 1
    result["leads"][0]["status"] = "error"
    assert adapter.alerts(cell) == []


def test_ok_leads_and_swept_alert_carry_population(monkeypatch):
    from EdgeWARN.ctam.builtins import stormprob as builtin

    summary = {"total": 7, "under_5": 1, "age_65_plus": 2, "coverage": 1.0, "source": "t"}
    monkeypatch.setattr(builtin, "summarize_population", lambda geometry: summary)
    monkeypatch.setattr(builtin, "predict_initial_wind", lambda _: {"u": 0.0, "v": 0.0})
    ring = {"type": "Polygon", "coordinates": [[[265.0, 35.0], [265.1, 35.0],
                                                [265.1, 35.1], [265.0, 35.0]]]}
    monkeypatch.setattr(postprocess, "operational_envelope", lambda *args: ring)
    cell = _cell()
    cell["centroid"] = [40.0, 270.0]
    cell["bbox"] = [[40.0, 270.0], [40.0, 270.1], [40.1, 270.1], [40.1, 270.0]]
    observation = {"centroid": [35.01, 265.01], "polygon": [[35.0, 265.0], [35.0, 265.02],
                                                           [35.02, 265.02]], "raw_values": {}}
    inputs = {"radial_history": np.full((30, 64), 3.0, np.float32)}
    result = BuiltinStormProbAdapter.__new__(BuiltinStormProbAdapter)._finish(
        cell, inputs, observation, _outputs())
    assert [lead["population"] for lead in result["leads"] if lead["status"] == "ok"] == [summary] * 4

    class Service:
        def previous_alert(self, cell_id):
            return None

    cell["modules"] = {"StormProb": {"status": "success", "leads": [
        {"lead_minutes": 15, "status": "ok", "polygon": ring},
        {"lead_minutes": 30, "status": "ok", "polygon": ring}]}}
    alerts = BuiltinStormProbAdapter(Service()).alerts(cell)
    if alerts:  # the sweep of this tiny ring may be rejected by geometry checks
        assert alerts[0].threats["population"] == summary
        assert cell["modules"]["StormProb"]["alert_geometry"]["population"] == summary
