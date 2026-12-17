"""Unit tests for the offline utilities (no database needed). Fictional data only."""

from __future__ import annotations

import json
import shutil
from collections import Counter
from pathlib import Path

import numpy as np
import pytest

from atlas_annotation.assignments import InfeasibleAllocation, parse_assignment_rows, plan_assignments
from atlas_annotation.candidates import build_candidate_sets
from atlas_annotation.config import ConfigError, load_config
from atlas_annotation.export import fleiss_kappa, summarise
from atlas_annotation.fileio import read_csv
from atlas_annotation.protocol import Q1_TEXT, Q2_TEXT
from atlas_annotation.sampling import stratified_sample
from atlas_annotation.validation import Candidate, Observation, ValidationError, parse_observations

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
DEMO_CONFIG = EXAMPLES / "study_demo.toml"


def obs(item, year=2021, stratum="A", atlas="L1", cands=None):
    return Observation(item, year, f"https://{item}.example/", f"summary {item}", f"FICTIONAL/{item}", atlas,
                       f"Label {atlas}", stratum,
                       candidates=[Candidate(c, f"Label {c}") for c in (cands or [atlas, "L2", "L3"])])


# ------------------------------------------------------------------ config

def test_demo_config_loads_with_exact_protocol_wording():
    cfg = load_config(DEMO_CONFIG)
    assert cfg.q1_text == Q1_TEXT == ("Do you think this label accurately represents the economic activity "
                                      "described in the summary?")
    assert cfg.q2_text == Q2_TEXT == ("Which of the following labels best describes the economic activity "
                                      "described in the summary?")
    assert cfg.k == 5 and cfg.raters_per_item == 2
    assert [e.code for e in cfg.exception_options] == ["none_of_these", "insufficient_information"]


def test_wording_change_requires_flag(tmp_path):
    text = DEMO_CONFIG.read_text().replace("accurately represents", "represents")
    p = tmp_path / "s.toml"
    p.write_text(text)
    with pytest.raises(ConfigError, match="wording"):
        load_config(p)
    assert "represents the economic" in load_config(p, allow_wording_change=True).q1_text


@pytest.mark.parametrize("needle,replacement,match", [
    ("k = 5", "", "candidates] k"),
    ("raters_per_item = 2", "", "raters_per_item"),
    ('annotators = ["R01", "R02", "R03"]', 'annotators = ["a@b.org"]', "pseudonym"),
    ('study_id = "atlas-demo"', 'study_id = "Bad ID"', "study_id"),
])
def test_research_parameters_are_required_and_validated(tmp_path, needle, replacement, match):
    p = tmp_path / "s.toml"
    p.write_text(DEMO_CONFIG.read_text().replace(needle, replacement))
    with pytest.raises(ConfigError, match=match):
        load_config(p)


# ------------------------------------------------------------------ validation

def test_demo_frame_is_valid():
    header, rows = read_csv(EXAMPLES / "frame_demo.csv")
    frame = parse_observations(header, rows, allowed_years=(2021, 2024), require_candidates=False,
                               require_weights=False)
    assert len(frame) == 38
    assert {o.year for o in frame} == {2021, 2024}


def _row(**over):
    base = {"item_id": "X1", "year": "2021", "url": "https://x.example/", "summary": "s", "cc_address": "c",
            "atlas_label_id": "L1", "atlas_label": "Label 1", "stratum": "A",
            "candidates": json.dumps([{"label_id": "L1", "label": "Label 1"}, {"label_id": "L2", "label": "Label 2"}]),
            "inclusion_probability": "0.5", "sampling_weight": "2"}
    base.update(over)
    return base


HEADER = list(_row().keys())


@pytest.mark.parametrize("over,match", [
    ({"year": "2019"}, "not one of the allowed years"),
    ({"summary": ""}, "summary is empty"),
    ({"candidates": "not json"}, "not valid JSON"),
    ({"candidates": json.dumps([{"label_id": "L2", "label": "Label 2"}, {"label_id": "L3", "label": "Label 3"}])},
     "appears 0 times"),
    ({"candidates": json.dumps([{"label_id": "L1", "label": "Label 1"}, {"label_id": "L1", "label": "Label 1"}])},
     "duplicate label_id"),
    ({"candidates": json.dumps([{"label_id": "L1", "label": "Label 1"}, {"label_id": "L2", "label": "label 1 "}])},
     "duplicate display labels"),
    ({"sampling_weight": "3"}, "not 1 / inclusion_probability"),
    ({"inclusion_probability": "0"}, r"must be in \(0, 1\]"),
    ({"summary": "bad\x00char"}, "control characters"),
])
def test_validation_rejects_bad_rows(over, match):
    with pytest.raises(ValidationError, match=match):
        parse_observations(HEADER, [_row(**over)], allowed_years=(2021, 2024), k=2)


def test_validation_rejects_duplicates_and_inconsistent_label_text():
    rows = [_row(), _row(item_id="X1")]
    with pytest.raises(ValidationError, match="duplicate item_id"):
        parse_observations(HEADER, rows, allowed_years=(2021,), k=2)
    rows = [_row(), _row(item_id="X2", url="https://y.example/", atlas_label="Label one",
                         candidates=json.dumps([{"label_id": "L1", "label": "Label one"},
                                                {"label_id": "L2", "label": "Label 2"}]))]
    with pytest.raises(ValidationError, match="has display text"):
        parse_observations(HEADER, rows, allowed_years=(2021,), k=2)
    rows = [_row(), _row(item_id="X2")]  # same URL-year-label unit under another id
    with pytest.raises(ValidationError, match="same URL-year-Atlas-label"):
        parse_observations(HEADER, rows, allowed_years=(2021,), k=2)


def test_validation_requires_k_candidates():
    with pytest.raises(ValidationError, match="but k = 3"):
        parse_observations(HEADER, [_row()], allowed_years=(2021,), k=3)


# ------------------------------------------------------------------ sampling

def frame_cells():
    out = []
    for year in (2021, 2024):
        for stratum, n in (("A", 10), ("B", 4)):
            out += [obs(f"{year}{stratum}{i:02d}", year, stratum) for i in range(n)]
    return out


def test_stratified_sample_probabilities_and_weights():
    sample, report = stratified_sample(frame_cells(), seed=1, default_n=2, n_per_cell={"2021|A": 5})
    cells = {(c["year"], c["stratum"]): c for c in report["cells"]}
    assert cells[(2021, "A")]["n_h"] == 5 and cells[(2021, "A")]["inclusion_probability"] == 0.5
    assert cells[(2024, "B")]["N_h"] == 4 and cells[(2024, "B")]["sampling_weight"] == 2.0
    counts = Counter((o.year, o.stratum) for o in sample)
    assert counts == {(2021, "A"): 5, (2021, "B"): 2, (2024, "A"): 2, (2024, "B"): 2}
    for o in sample:
        c = cells[(o.year, o.stratum)]
        assert o.inclusion_probability == c["n_h"] / c["N_h"]
        assert o.sampling_weight == c["N_h"] / c["n_h"]
    assert len({o.item_id for o in sample}) == len(sample)  # without replacement


def test_sampling_is_reproducible_and_cells_independent():
    a, _ = stratified_sample(frame_cells(), seed=7, default_n=3, n_per_cell={})
    b, _ = stratified_sample(frame_cells(), seed=7, default_n=3, n_per_cell={})
    c, _ = stratified_sample(frame_cells(), seed=7, default_n=3, n_per_cell={"2024|B": 4})
    assert [o.item_id for o in a] == [o.item_id for o in b]
    pick = lambda s, y, st: [o.item_id for o in s if (o.year, o.stratum) == (y, st)]  # noqa: E731
    assert pick(a, 2021, "A") == pick(c, 2021, "A")  # other cells unaffected by one cell's change
    d, _ = stratified_sample(frame_cells(), seed=8, default_n=3, n_per_cell={})
    assert [o.item_id for o in a] != [o.item_id for o in d]


def test_sampling_errors_are_reported_not_silenced():
    with pytest.raises(ValidationError, match="only N_h = 4"):
        stratified_sample(frame_cells(), seed=1, default_n=5, n_per_cell={})
    with pytest.raises(ValidationError, match="absent from the frame"):
        stratified_sample(frame_cells(), seed=1, default_n=1, n_per_cell={"2022|A": 1})
    with pytest.raises(ValidationError, match="no allocation"):
        stratified_sample(frame_cells(), seed=1, default_n=None, n_per_cell={"2021|A": 1})
    sample, report = stratified_sample(frame_cells(), seed=1, default_n=5, n_per_cell={}, on_insufficient="census")
    assert any("census" in w for w in report["warnings"])
    assert all(o.inclusion_probability == 1.0 for o in sample if o.stratum == "B")


def test_sampling_warns_when_a_year_is_missing():
    only_2021 = [o for o in frame_cells() if o.year == 2021]
    _, report = stratified_sample(only_2021, seed=1, default_n=1, n_per_cell={}, allowed_years=(2021, 2024))
    assert any("2024 has no observations" in w for w in report["warnings"])


# ------------------------------------------------------------------ candidates

def test_forced_inclusion_candidates():
    taxonomy = {f"L{i}": f"Label {i}" for i in range(1, 7)}
    label_ids = list(taxonomy)
    # Label vectors: unit axes; summary closest to L2 > L3 > L4 > L5 > L1 (atlas) > L6.
    lv = np.eye(6)
    sv = np.array([[0.3, 0.9, 0.8, 0.7, 0.6, 0.1]])
    o = obs("S1", atlas="L1", cands=["L1", "L2"])
    o.candidates = None
    o.atlas_label = "Label 1"
    out = build_candidate_sets([o], taxonomy, label_ids, lv, ["S1"], sv, k=4)[0]
    ids = [c.label_id for c in out.candidates]
    assert ids == ["L2", "L3", "L4", "L1"]  # k-1 nearest alternatives + Atlas label (rank 5)
    assert {c.label_id: c.rank for c in out.candidates} == {"L2": 1, "L3": 2, "L4": 3, "L1": 5}
    # When the Atlas label is itself among the nearest, k-1 *other* labels are still added.
    sv2 = np.array([[1.0, 0.9, 0.8, 0.7, 0.6, 0.1]])
    out2 = build_candidate_sets([o], taxonomy, label_ids, lv, ["S1"], sv2, k=4)[0]
    assert sorted(c.label_id for c in out2.candidates) == ["L1", "L2", "L3", "L4"]


def test_candidates_reject_duplicate_display_names_and_missing_vectors():
    o = obs("S1", atlas="L1")
    o.candidates = None
    o.atlas_label = "Label 1"
    with pytest.raises(ValidationError, match="duplicate display names"):
        build_candidate_sets([o], {"L1": "Label 1", "L2": "label 1"}, ["L1", "L2"], np.eye(2), ["S1"],
                             np.ones((1, 2)), k=2)
    with pytest.raises(ValidationError, match="no summary embedding"):
        build_candidate_sets([o], {"L1": "Label 1", "L2": "Label 2"}, ["L1", "L2"], np.eye(2), ["OTHER"],
                             np.ones((1, 2)), k=2)


# ------------------------------------------------------------------ assignments

def cand_ids(n):
    return {f"I{i:03d}": ["A", "B", "C", "D"] for i in range(n)}


def test_assignment_overlap_balance_and_independence():
    rows, report = plan_assignments(study_id="s", candidate_ids=cand_ids(17), annotators=["R1", "R2", "R3", "R4"],
                                    raters_per_item=2, seed=3)
    per_item = Counter(r["item_id"] for r in rows)
    assert set(per_item.values()) == {2}
    loads = Counter(r["annotator"] for r in rows)
    assert max(loads.values()) - min(loads.values()) <= 1
    assert len({(r["annotator"], r["item_id"]) for r in rows}) == len(rows)
    for a in loads:
        assert sorted(r["queue_position"] for r in rows if r["annotator"] == a) == list(range(1, loads[a] + 1))
    orders = [tuple(json.loads(r["candidate_order"])) for r in rows]
    assert all(sorted(o) == ["A", "B", "C", "D"] for o in orders)
    assert len(set(orders)) > 1  # shuffled independently
    rows2, _ = plan_assignments(study_id="s", candidate_ids=cand_ids(17), annotators=["R1", "R2", "R3", "R4"],
                                raters_per_item=2, seed=3)
    assert rows == rows2


@pytest.mark.parametrize("kwargs,match", [
    ({"annotators": ["R1"], "raters_per_item": 2}, "only 1 are available"),
    ({"annotators": ["R1", "R2"], "raters_per_item": 2, "max_items_per_annotator": 3}, "exceed capacity"),
    ({"annotators": ["R1", "R1"], "raters_per_item": 1}, "duplicate"),
    ({"annotators": ["x@y.org"], "raters_per_item": 1}, "invalid pseudonym"),
])
def test_infeasible_assignment_is_reported(kwargs, match):
    with pytest.raises(InfeasibleAllocation, match=match):
        plan_assignments(study_id="s", candidate_ids=cand_ids(5), seed=1, **kwargs)


def test_assignment_csv_validation():
    rows, _ = plan_assignments(study_id="s", candidate_ids=cand_ids(3), annotators=["R1", "R2"],
                               raters_per_item=2, seed=1)
    as_csv = [{k: str(v) for k, v in r.items()} for r in rows]
    assert len(parse_assignment_rows(as_csv, "s", cand_ids(3))) == 6
    bad = [dict(r) for r in as_csv]
    bad[0]["candidate_order"] = json.dumps(["A", "B", "C", "X"])
    with pytest.raises(ValidationError, match="not a permutation"):
        parse_assignment_rows(bad, "s", cand_ids(3))
    with pytest.raises(ValidationError, match="have no assignment"):
        parse_assignment_rows(as_csv, "s", cand_ids(4))


# ------------------------------------------------------------------ export statistics

def erow(item, ann, year, q1, q2_label=None, exc=None, atlas="A", w=2.0):
    status = "complete" if (q2_label or exc) else ("q1_only" if q1 else "not_started")
    return {"item_id": item, "annotator": ann, "year": year, "sampling_weight": w, "status": status,
            "q1_accept": q1 or "", "q2_label_id": q2_label or "", "q2_exception_code": exc or "",
            "q2_chose_atlas": "" if not q2_label else ("yes" if q2_label == atlas else "no")}


def test_fleiss_kappa_known_values():
    assert fleiss_kappa([["y", "y"], ["n", "n"]]) == pytest.approx(1.0)
    # 2 items agree yes, 2 disagree: P=0.5, p_yes=0.75 -> Pe=0.625 -> kappa=-1/3
    assert fleiss_kappa([["y", "y"], ["y", "y"], ["y", "n"], ["y", "n"]]) == pytest.approx(-1 / 3)
    assert fleiss_kappa([["y", "y"], ["y", "y"]]) is None


def test_summary_denominators_weights_and_exceptions():
    rows = [
        erow("I1", "R1", 2021, "yes", "A", w=1.0), erow("I1", "R2", 2021, "yes", "A", w=1.0),
        erow("I2", "R1", 2021, "no", "B", w=3.0), erow("I2", "R2", 2021, "yes", None, "none_of_these", w=3.0),
        erow("I3", "R1", 2024, "no", None, w=2.0), erow("I3", "R2", 2024, None, w=2.0),
    ]
    s = summarise(rows, "s")
    c = s["completion"]
    assert (c["assignments"], c["complete"], c["q1_only"], c["not_started"]) == (6, 4, 1, 1)
    r21 = s["descriptive_rates_by_year"]["2021"]
    assert (r21["q1_yes"]["numerator"], r21["q1_yes"]["denominator"]) == (3, 4)
    # item-level: I1 = 1.0 (w 1), I2 = 0.5 (w 3) -> (1*1 + 3*0.5) / 4 = 0.625
    assert r21["q1_yes_item_weighted"]["rate"] == pytest.approx(0.625)
    # Q2: label answers only (exception excluded from denominator)
    assert (r21["q2_atlas_chosen"]["numerator"], r21["q2_atlas_chosen"]["denominator"]) == (2, 3)
    assert r21["q2_exceptions"]["count"] == 1 and r21["q2_exceptions"]["share_of_q2_answers"] == pytest.approx(0.25)
    r24 = s["descriptive_rates_by_year"]["2024"]
    assert r24["q1_yes"]["denominator"] == 1 and r24["q2_atlas_chosen"]["denominator"] == 0
    assert r24["q2_atlas_chosen"]["rate"] is None
    assert s["agreement"]["q1"]["items"] == 2 and s["agreement"]["q1"]["percent_agreement"] == 0.5


def test_full_offline_pipeline_on_fictional_data(tmp_path):
    """make_demo_embeddings -> prepare_samples -> build_candidates -> make_assignments (CLI level)."""
    import subprocess
    import sys

    backend = Path(__file__).resolve().parents[1]
    cfg = str(EXAMPLES / "study_demo.toml")
    t = str(tmp_path)

    def run(*args, ok=True):
        res = subprocess.run([sys.executable, *args], capture_output=True, text=True, cwd=backend)
        assert (res.returncode == 0) == ok, res.stdout + res.stderr
        return res

    run(str(EXAMPLES / "make_demo_embeddings.py"), "--out-dir", t)
    run("prepare_samples.py", "--config", cfg, "--frame", str(EXAMPLES / "frame_demo.csv"), "--out-dir", t)
    again = run("prepare_samples.py", "--config", cfg, "--frame", str(EXAMPLES / "frame_demo.csv"),
                "--out-dir", t, ok=False)
    assert "refusing to overwrite" in again.stderr
    run("build_candidates.py", "--config", cfg, "--input", f"{t}/sample.csv", "--taxonomy",
        str(EXAMPLES / "taxonomy_demo.csv"), "--label-embeddings", f"{t}/labels_demo.npz",
        "--summary-embeddings", f"{t}/summaries_demo.npz", "--output", f"{t}/sample_c.csv",
        "--provenance-out", f"{t}/prov.json")
    run("make_assignments.py", "--config", cfg, "--sample", f"{t}/sample_c.csv", "--out-dir", t)
    report = json.loads((tmp_path / "sampling_report.json").read_text())
    assert report["sample_total_n"] == 17 and report["seed"] == 20261208
    prov = json.loads((tmp_path / "prov.json").read_text())
    assert prov["k"] == 5 and "FICTIONAL" in prov["embedding_model"]
    header, rows = read_csv(tmp_path / "sample_c.csv")
    sample = parse_observations(header, rows, allowed_years=(2021, 2024), k=5)
    assert all(sum(c.label_id == o.atlas_label_id for c in o.candidates) == 1 for o in sample)
    a = json.loads((tmp_path / "assignment_report.json").read_text())
    assert a["total_assignments"] == 34 and a["load_max"] - a["load_min"] <= 1

def test_no_study_data_in_public_site_files():
    """No observation (item IDs, URLs, summaries, labels) in web/ or docs/ (incl. search index)."""
    _, rows = read_csv(EXAMPLES / "frame_demo.csv")
    _, tax = read_csv(EXAMPLES / "taxonomy_demo.csv")
    needles = {r["item_id"] for r in rows} | {r["url"] for r in rows} | {r["summary"][:40] for r in rows}
    needles |= {t["label_id"] for t in tax} | {t["label"] for t in tax if len(t["label"]) > 12}
    repo = Path(__file__).resolve().parents[2]
    offenders = []
    for root in (repo / "web", repo / "docs"):
        for p in root.rglob("*"):
            if p.is_file() and p.suffix in {".html", ".js", ".json", ".css", ".qmd", ".yml", ".md", ".txt"}:
                text = p.read_text(errors="ignore")
                offenders += [f"{p.relative_to(repo)}: {n}" for n in needles if n in text]
    assert not offenders, offenders[:10]
    search = (repo / "docs" / "search.json").read_text()
    assert "annotation.html" not in search


def test_rendered_site_copy_matches_source():
    """docs/ is generated by `quarto render`; the annotation files must be verbatim copies of web/."""
    repo = Path(__file__).resolve().parents[2]
    src, out = repo / "web", repo / "docs"
    files = [src / "annotation.html", *sorted(p for p in (src / "annotation").rglob("*") if p.is_file())]
    assert len(files) > 5
    stale = [str(f.relative_to(src)) for f in files
             if not (out / f.relative_to(src)).is_file() or (out / f.relative_to(src)).read_bytes() != f.read_bytes()]
    assert not stale, f"re-render the site (cd web && quarto render talks.qmd); stale in docs/: {stale}"
    extra = [str(p.relative_to(out)) for p in (out / "annotation").rglob("*")
             if p.is_file() and not (src / p.relative_to(out)).is_file()]
    assert not extra, f"files in docs/annotation with no source in web/annotation: {extra}"
    assert (out / "CNAME").read_text().strip() == "www.urbaneconomies.co.uk"


# ------------------------------------------------------------------ provisioning
def test_invite_redirect_rules():
    from provision_annotators import check_redirect
    hosted, local_api = "https://abcdefghijklmnopqrst.supabase.co", "http://127.0.0.1:54321"
    page, local_page = "https://www.urbaneconomies.co.uk/annotation.html", "http://127.0.0.1:4321/annotation.html"
    check_redirect(page, hosted)
    check_redirect(local_page, local_api)
    with pytest.raises(ValidationError, match="https"):
        check_redirect("http://www.urbaneconomies.co.uk/annotation.html", hosted)
    with pytest.raises(ValidationError, match="hosted Supabase project"):
        check_redirect(local_page, hosted)
    check_redirect(local_page, hosted, allow_local=True)       # explicit testing opt-in
    with pytest.raises(ValidationError, match="https"):        # the opt-in never allows plain http elsewhere
        check_redirect("http://evil.example/annotation.html", hosted, allow_local=True)


# ------------------------------------------------------------------ Atlas node-sample import
NODE_HEADER = ["parent_url", "summary", "year", "node_0", "combined_label_0", "node_2", "combined_label_2",
               "node_3", "combined_label_3", "cc_url"]


def node_row(url, year, n0, n2, n3):
    return {"parent_url": url, "summary": f"FICTIONAL summary of {url}", "year": str(year),
            "node_0": n0, "combined_label_0": f"Label {n0} - fictional" if n0 else "",
            "node_2": n2, "combined_label_2": f"Label {n2} - fictional" if n2 else "",
            "node_3": n3, "combined_label_3": f"Label {n3} - fictional" if n3 else "",
            "cc_url": f"FICTIONAL-CC/{url}"}


def test_import_node_sample_maps_node_0_to_the_atlas_label(tmp_path):
    from import_node_sample import convert, main
    rows = [node_row("a.example", 2021, "U21_1", "U24_2", "T24_3"),
            node_row("b.example", 2024, "U24_2", "U21_1", "")]   # fewer candidates are allowed
    header, out = convert(NODE_HEADER, rows, item_prefix="p1", placeholder_weights=True)
    assert [r["item_id"] for r in out] == ["p1-001", "p1-002"]
    sample = parse_observations(header, out, allowed_years=(2021, 2024))
    a, b = sample
    assert (a.url, a.year, a.cc_address) == ("a.example", 2021, "FICTIONAL-CC/a.example")
    assert (a.atlas_label_id, a.atlas_label) == ("U21_1", "Label U21_1 - fictional")
    assert [(c.label_id, c.rank) for c in a.candidates] == [("U21_1", 1), ("U24_2", 2), ("T24_3", 3)]
    assert [c.label_id for c in b.candidates] == ["U24_2", "U21_1"]
    assert (a.inclusion_probability, a.sampling_weight, a.stratum) == (1.0, 1.0, "pilot")
    assert a.extra == {"source_row": "2", "source_node_columns": "node_0,node_2,node_3"}
    assert b.extra["source_node_columns"] == "node_0,node_2"
    # Without placeholder weights there are no weight columns at all.
    header2, _ = convert(NODE_HEADER, rows, item_prefix="p1")
    assert "sampling_weight" not in header2

    # CLI: writes the sample and a provenance record, and refuses to overwrite.
    src = tmp_path / "nodes.csv"
    import csv as _csv
    with src.open("w", newline="", encoding="utf-8") as f:
        w = _csv.DictWriter(f, fieldnames=NODE_HEADER)
        w.writeheader()
        w.writerows(rows)
    args = ["--input", str(src), "--output", str(tmp_path / "s.csv"), "--provenance-out",
            str(tmp_path / "p.json"), "--item-prefix", "p1", "--placeholder-weights"]
    main(args + ["--dry-run"])
    assert not (tmp_path / "s.csv").exists() and not (tmp_path / "p.json").exists()
    main(args)
    prov = json.loads((tmp_path / "p.json").read_text())
    assert prov["rows"] == 2 and prov["mapping"]["atlas_label"] == "node_0 / combined_label_0"
    assert "NOT a probability sample" in prov["mapping"]["weights"]
    with pytest.raises(SystemExit):
        main(args)


@pytest.mark.parametrize("mutate, match", [
    (lambda h, r: (h, [dict(r[0], node_0="", combined_label_0="")]), "Atlas label\\) is empty"),
    (lambda h, r: (h, [dict(r[0], combined_label_2="")]), "both be filled or both empty"),
    (lambda h, r: (h, [dict(r[0], node_3="U21_1", combined_label_3="Label U21_1 - fictional")]),
     "appears 2 times in candidates"),
    (lambda h, r: ([c for c in h if c != "combined_label_3"], r), "node_3 has no combined_label_3"),
    (lambda h, r: ([c for c in h if c != "cc_url"], r), "missing source column"),
])
def test_import_node_sample_rejects_bad_rows(mutate, match):
    from import_node_sample import convert
    header, rows = mutate(list(NODE_HEADER), [node_row("a.example", 2021, "U21_1", "U24_2", "T24_3")])
    with pytest.raises(ValidationError, match=match):
        convert(header, rows, item_prefix="p1")


def test_import_node_sample_atlas_slot_must_exist():
    from import_node_sample import convert
    with pytest.raises(ValidationError, match="no node_1 column"):
        convert(NODE_HEADER, [node_row("a.example", 2021, "U21_1", "U24_2", "T24_3")], item_prefix="p1",
                atlas_slot=1)
