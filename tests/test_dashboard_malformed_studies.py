"""How the dashboard copes with study files that do not have the expected shape.

Study files are written by agents and by hand, so their shape is not guaranteed. One malformed
study used to make the whole studies list fail, or its detail view fail to open. Cases covered:

* ``warm_start`` in versions.json written as a sentence (a string): version_kind() raised and
  /api/state failed as a whole;
* trajectory/metrics_history.json as a bare list instead of {"rows": [...]}: the detail raised;
* NaN in metrics_history.json / progress.jsonl: Python reads and writes it, but the output is not
  JSON, so the browser's JSON.parse rejected the whole payload.

Contract: a study the reader cannot make sense of is still listed (marked ``unreadable``) without
affecting the others, and every response is strict JSON with non-finite floats written as null.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "dashboard" / "server"))
import app  # noqa: E402


def mk(root: Path, sid: str, **spec) -> Path:
    d = root / sid
    d.mkdir(parents=True)
    (d / "study.yaml").write_text(json.dumps({"study_id": sid, "title": f"T-{sid}",
                                              "legacy_simulator": "from_scratch", **spec}))
    return d


def strict(obj) -> dict:
    """Round-trip through the response encoder and a strict decoder (what the browser does)."""
    def no_const(c):
        raise ValueError(f"non-JSON constant {c}")
    return json.loads(app.dumps(obj), parse_constant=no_const)


def test_string_warm_start_does_not_break_the_list(tmp_path, monkeypatch):
    root = tmp_path / "studies"
    d = mk(root, "t_ws")
    mk(root, "t_ok")
    (d / "versions.json").write_text(json.dumps({"current": "v2", "versions": [
        {"id": "v1", "parent": None, "created_at": 1793300000},
        {"id": "v2", "parent": "v1", "created_at": 1793400000,
         "warm_start": "continue v1 from step 3, same population", "snapshot": 7}]}))
    monkeypatch.setattr(app, "STUDIES_ROOT", root)
    items = {it["study_id"]: it for it in app.build_state()["studies"]}
    assert set(items) == {"t_ws", "t_ok"}
    assert items["t_ws"]["version"] == {"current": "v2", "count": 2} and not items["t_ws"].get("unreadable")
    vs, cur = app.versions_view(d)
    assert cur == "v2" and vs[1]["kind"] == "version" and vs[1]["branch_of"] is None and vs[1]["fork_step"] is None
    det = app.build_detail(d)
    assert det["current_version"] == "v2" and det["events"]
    assert app.version_dir(d, "v1") == (None, True)          # missing snapshot: unknown version, no exception


def test_bare_list_metrics_with_nan(tmp_path):
    d = mk(tmp_path, "t_m")
    (d / "trajectory").mkdir()
    (d / "trajectory" / "metrics_history.json").write_text(
        '[{"step": 0, "x": 1.5}, {"step": 1, "x": NaN}, "junk", {"step": 2, "x": Infinity}]')
    (d / "trajectory" / "progress.jsonl").write_text(
        '{"step": 0, "n_steps": 3, "metrics": {"x": NaN}}\n'
        '{"step": 1, "n_steps": 3, "metrics": "oops"}\n'
        '[1, 2]\n'
        '{"step": 2, "n_steps": 3, "metrics": {"x": 0.5}}\n'
        '{"step": 3, "n_st')                                   # a torn line while the run is still appending
    det = strict(app.build_detail(d))
    assert [r["step"] for r in det["metrics_rows"]] == [0, 1, 2]
    assert det["metrics_rows"][1]["x"] is None and det["metrics_rows"][2]["x"] is None
    assert [r["step"] for r in det["progress_rows"]] == [0, 1, 2]
    assert det["progress_rows"][0]["x"] is None and det["progress_rows"][2]["x"] == 0.5
    assert det["progress"]["step"] == 2


def test_unreadable_study_is_listed_alone(tmp_path, monkeypatch):
    root = tmp_path / "studies"
    mk(root, "t_bad")
    mk(root, "t_ok")
    real = app.compute_stages

    def boom(paths, *a, **kw):
        if paths["study"].parent.name == "t_bad":
            raise RuntimeError("unforeseen shape")
        return real(paths, *a, **kw)
    monkeypatch.setattr(app, "compute_stages", boom)
    monkeypatch.setattr(app, "STUDIES_ROOT", root)
    items = {it["study_id"]: it for it in app.build_state()["studies"]}
    assert set(items) == {"t_bad", "t_ok"}
    assert items["t_bad"]["unreadable"] is True and items["t_bad"]["progress"] == {"done": 0, "total": 0}
    assert not items["t_ok"].get("unreadable") and items["t_ok"]["progress"]["done"] == 1


def test_non_object_study_yaml_and_narratives(tmp_path, monkeypatch):
    root = tmp_path / "studies"
    d = mk(root, "t_y")
    (d / "study.yaml").write_text('["not", "an", "object"]')
    (d / "narrative").mkdir()
    (d / "narrative" / "sv-init.json").write_text('"just text"')
    (d / "narrative" / "sv-run.json").write_text(json.dumps({"narrative": "ran", "ts": "2026-11-30T08:00:00Z"}))
    (d / "reports").mkdir()
    (d / "reports" / "report.md").write_bytes(b"report \xff\xfe\x80 not utf-8")
    monkeypatch.setattr(app, "STUDIES_ROOT", root)
    assert [it["study_id"] for it in app.build_state()["studies"]] == ["t_y"]
    det = app.build_detail(d)
    assert det["study_id"] == "t_y" and det["report_md"]
    narr = app.read_narratives(d / "narrative")
    assert set(narr) == {"sv-run"} and isinstance(narr["sv-run"]["ts"], float)


def test_dumps_is_strict_json():
    assert app.dumps({"a": [1.0, float("nan")], "b": {"c": float("-inf")}, "d": "x"}) == \
        '{"a": [1.0, null], "b": {"c": null}, "d": "x"}'
    assert app.dumps({"a": 1}) == '{"a": 1}'
