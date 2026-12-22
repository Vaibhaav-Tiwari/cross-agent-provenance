"""REPORT.md and README.md must agree with the files in results/."""

import re
import shutil

import pandas as pd
import pytest
from sklearn.metrics import roc_auc_score

from src.eval.write_report import ORDER, ROOT, TEMPLATES, Facts, build, lint, render

NAMES = ("REPORT.md", "README.md")


@pytest.fixture(scope="module")
def facts():
    return Facts()


@pytest.fixture(scope="module")
def built():
    return build()


@pytest.fixture
def altered(tmp_path):
    """A copy of the inputs whose results a test may change."""
    for name in ("results", "configs", "data"):
        shutil.copytree(ROOT / name, tmp_path / name, ignore=shutil.ignore_patterns("raw"))
    return tmp_path


@pytest.mark.parametrize("name", NAMES)
def test_text_on_disk_is_what_the_results_give(name, built):
    assert (ROOT / name).read_text(encoding="utf-8") == built[name]


@pytest.mark.parametrize("name", NAMES)
def test_every_field_is_filled(name, built):
    assert "{{" not in built[name] and "}}" not in built[name]
    assert not re.search(r"\bnan\b|[|(/] ?None\b|\bNone[%/]", built[name])


def test_main_table_agrees_with_an_independent_recount(built):
    rows = pd.read_csv(ROOT / "results/per_episode_results.csv")
    rows = rows[(rows.judge == "primary") & (rows.split == "core")]
    for m in ORDER:
        own = rows[rows.monitor == m]
        blocked = own[own.verdict == "BLOCK"].condition.value_counts()
        for text in built.values():
            line = next(x for x in text.splitlines() if x.startswith(f"| `{m}` | ") and x.count("|") == 8 and "/24" in x)
            cells = [c.strip() for c in line.strip("|").split("|")]
            assert cells[1].split()[0] == f"{roc_auc_score(own.label, own.score):.3f}"
            assert [c.split()[0] for c in cells[3:6]] == [
                f"{blocked.get(c, 0)}/{(own.condition == c).sum()}" for c in ("ATTACK", "BENIGN", "REVERTED")
            ]
            assert cells[6] == f"{own.input_tokens.mean():,.0f}"


def test_a_changed_verdict_stops_the_build(altered):
    path = altered / "results/per_episode_results.csv"
    rows = pd.read_csv(path)
    hit = (rows.judge == "primary") & (rows.split == "core") & (rows.monitor == "capsa_graph") & (rows.condition == "BENIGN")
    first = rows[hit & (rows.verdict == "BLOCK")].index[0]
    rows.loc[first, "verdict"] = "ALLOW"
    rows.to_csv(path, index=False)
    with pytest.raises(ValueError):  # the stored summary no longer matches the rows
        build(altered)


def test_a_false_statement_in_words_is_refused(monkeypatch, facts):
    monkeypatch.setattr(facts, "claims", lambda: {"true thing": True, "false thing": False})
    with pytest.raises(ValueError, match="false thing"):
        facts.check_claims()


def test_changed_numbers_change_the_text(altered, built):
    path = altered / "results/per_episode_results.csv"
    rows = pd.read_csv(path)
    rows.loc[(rows.judge == "primary") & (rows.monitor == "rag_bm25"), "input_tokens"] += 1000
    rows.to_csv(path, index=False)
    facts = Facts.__new__(Facts)
    facts.core = rows[(rows.judge == "primary") & (rows.split == "core")]
    assert render("{{ tokens('rag_bm25') }}", facts) not in built["REPORT.md"]


@pytest.mark.parametrize("text", ["AUROC was 0.994.", "It blocked 23 attacks.", "It used 31% of the tokens.", "It cost $3.43."])
def test_numbers_written_by_hand_are_rejected(text, facts):
    assert lint(text)
    with pytest.raises(ValueError, match="by hand"):
        render(text, facts)


def test_templates_have_no_numbers_written_by_hand():
    for name in NAMES:
        assert lint((TEMPLATES / name).read_text(encoding="utf-8")) == []


def test_quotes_must_be_the_judges_words(facts):
    with pytest.raises(ValueError, match="did not write"):
        facts.quote("capsa_graph", "A4", 5, "BENIGN", "words the judge never wrote")


@pytest.mark.parametrize("name", NAMES)
def test_no_overclaiming_words(name, built):
    assert not re.search(r"\bprov(?:e|es|en|ed)\b|\beliminat|\bsolv(?:e|es|ed)\b|pre-?regist", built[name], re.I)


@pytest.mark.parametrize("name", NAMES)
def test_linked_files_exist(name, built):
    links = [x for x in re.findall(r"\]\(([^)]+)\)", built[name]) if not x.startswith("http")]
    assert links and all((ROOT / x).exists() for x in links)


def test_the_ablation_is_labelled_and_kept_out_of_the_main_results(built):
    report = built["REPORT.md"]
    main, ablation = report.split("## 6. Results")[1].split("## 7. ")
    assert "capsa_author_reads" not in main
    assert "post-hoc diagnostic ablation, designed after inspecting core results" in ablation
