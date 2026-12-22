"""Figures from synthetic results, in temporary folders only, and the figure audit."""

import matplotlib.pyplot as plt
import numpy as np
import pytest
from PIL import Image

from src.eval.metrics import summarise
from src.viz import audit_figures
from src.viz.make_figures import fig2_pareto, make_all
from tests.helpers import synthetic_results
from tests.test_metrics import CONFIG, fake_failure, fake_score


@pytest.fixture(scope="module")
def figures(tmp_path_factory):
    directory = tmp_path_factory.mktemp("figures")
    summary = summarise(synthetic_results(CONFIG, fake_score, fail=fake_failure), CONFIG)
    for judge in ("primary", "cheap"):
        make_all(summary, judge, directory)
    return directory


def test_all_figures_pass_the_audit(figures):
    report = audit_figures.audit(figures)
    assert not any(report.values()), report
    assert len(report) == 1 + 1 + 3 * 2  # styles, the diagram, three data figures for each judge


@pytest.mark.parametrize("spread", [0, 60])
def test_fig2_text_covers_no_point_or_interval(spread):
    """Holds for identical and for well separated results, because names are in a legend outside the panels."""
    summary = summarise(synthetic_results(CONFIG, lambda m, e: 20 + spread * e.metadata.label), CONFIG)
    fig = fig2_pareto(summary, "cheap")
    fig.canvas.draw()
    legend, note = fig.legends[0].get_window_extent(), fig.texts[0]
    assert len(fig.legends[0].texts) == 5 and "in-sample" in note.get_text()
    for ax in fig.axes:
        assert not ax.get_window_extent().overlaps(legend) and not ax.get_tightbbox().overlaps(note.get_window_extent())
        assert [t.get_text() for t in ax.texts] == ["chance"]
        text = ax.texts[0].get_window_extent()
        tokens = [m["cost"]["mean_input_tokens"] for m in summary["judges"]["cheap"]["splits"]["core"]["monitors"].values()]
        assert text.x0 > ax.transData.transform((max(tokens), 0))[0] + 20
    plt.close(fig)


def test_undefined_values_do_not_break_the_figures(tmp_path):
    """Everything failed for one monitor, and no calibration data."""
    frame = synthetic_results(CONFIG, fake_score, judges=("primary",), fail=lambda m, e: "refusal" if m == "rag_bm25" else None)
    make_all(summarise(frame[frame.split == "core"], CONFIG), "primary", tmp_path)
    assert len(list(tmp_path.iterdir())) == 8


def test_audit_catches_bad_figures(tmp_path):
    Image.fromarray(np.full((1500, 2400), 255, np.uint8)).save(tmp_path / "fig1_x.png", dpi=(100, 100))
    problems = " ".join(audit_figures.audit(tmp_path)["fig1_x"])
    assert "PDF is missing" in problems and "DPI" in problems and "empty" in problems
    dark = np.full((1500, 2400), 255, np.uint8)
    dark[::3] = 0
    Image.fromarray(dark).save(tmp_path / "fig2_x.png", dpi=(300, 300))
    assert audit_figures.audit_png(tmp_path / "fig2_x.png") == ["content touches the edge and may be cut off"]
    assert audit_figures.audit(tmp_path / "none")["figures"]
