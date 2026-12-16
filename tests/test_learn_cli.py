"""The learning commands on a throwaway data folder: import, report, change, loops. Synthetic data only."""

from __future__ import annotations

import json

import pytest

from live_clipper import cli
from live_clipper import learning_loops as L


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("LIVE_CLIPPER_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(L, "PERMUTATIONS", 99)
    monkeypatch.setattr(L, "BOOTSTRAP", 49)
    return tmp_path


def test_import_dry_run_then_real_then_report_and_change(home, capsys):
    f = home / "r.csv"
    f.write_text("platform,post_id,observed_at,views\nyoutube,vid0001,2027-01-15T10:00:00+00:00,100\n"
                 "myspace,x,2027-01-15T10:00:00+00:00,5\n", encoding="utf-8")
    assert cli.main(["metrics", "import", str(f), "--dry-run"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["added"] == 1 and out["dry_run"] and out["rejected"][0]["row"] == 2
    assert cli.main(["metrics", "import", str(f)]) == 0
    assert json.loads(capsys.readouterr().out)["added"] == 1
    assert cli.main(["metrics", "import", str(f)]) == 0
    assert json.loads(capsys.readouterr().out)["already_there"] == 1

    assert cli.main(["learn", "report"]) == 0
    text = capsys.readouterr().out
    assert text.startswith("Learning snapshot 1:") and "without a clip 1" in text and "Next:" in text
    assert cli.main(["learn", "report", "--json", "--no-save"]) == 0
    rep = json.loads(capsys.readouterr().out)
    assert "id" not in rep and rep["coverage"]["without_clip"] == 1

    assert cli.main(["learn", "change", "--loop", "post_hour", "--what", "evening posts",
                     "--since", "2027-01-20T18:00:00+00:00"]) == 0
    assert "Recorded change #1" in capsys.readouterr().out
    assert cli.main(["learn", "change", "--loop", "nope", "--what", "x"]) == 2
    assert cli.main(["learn", "change", "--loop", "post_hour"]) == 2
    for bad in ("tomorrow", "2027-01-20T18:00:00"):                     # unreadable, or no time zone
        assert cli.main(["learn", "change", "--loop", "post_hour", "--what", "x", "--since", bad]) == 2
    capsys.readouterr()
    assert cli.main(["learn", "report", "--json", "--no-save"]) == 0
    assert {c["change"] for c in json.loads(capsys.readouterr().out)["changes"]} <= {1}   # nothing else kept


def test_missing_file_and_loop_list(home, capsys):
    assert cli.main(["metrics", "import", str(home / "absent.csv")]) == 1
    assert "Could not read" in capsys.readouterr().err
    assert cli.main(["learn", "loops"]) == 0
    listed = capsys.readouterr().out.splitlines()
    assert len(listed) == len(L.LOOPS) and any("described only" in x for x in listed)
