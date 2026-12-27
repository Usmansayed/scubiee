from pipeline.dirty_ledger import DirtyLedger


def test_rewrite_extends_only_that_path_quiet_window():
    """Bulk/poll discovery keeps the long debounce and the long rewrite window."""
    ledger = DirtyLedger(debounce_ms=1500, rewrite_debounce_ms=2500)

    ledger.mark(["a.py", "b.py"], reason="disk_poll", now=0.0)
    ledger.mark(["a.py"], reason="disk_poll", now=1.0)

    assert ledger.due_paths(now=1.6) == ["b.py"]
    assert ledger.due_paths(now=3.6) == ["a.py"]


def test_hot_rewrite_extends_only_that_path_on_the_hot_window():
    """A save rewrite restarts its own quiet window — on the 250ms hot budget.

    Since 0.3.131 a save cannot wait out the 2.5s bulk rewrite window: the file
    has to be in map within 5s, and the embed stage alone costs ~1.7s here.
    """
    ledger = DirtyLedger(debounce_ms=1500, rewrite_debounce_ms=2500, hot_debounce_ms=250)

    ledger.mark(["a.py", "b.py"], reason="write", now=0.0)
    ledger.mark(["a.py"], reason="write", now=1.0)

    assert ledger.due_paths(now=0.3) == ["b.py"], "b.py settled on the hot window"
    assert ledger.due_paths(now=1.2) == []
    assert ledger.due_paths(now=1.26) == ["a.py"], "quiet window from the last save"


def test_complete_without_publish_reports_overlay_ready():
    ledger = DirtyLedger()

    ledger.mark(["a.py"], reason="write", now=0.0)
    ledger.begin(["a.py"])
    ledger.complete(["a.py"], published=False)

    assert ledger.snapshot()["paths"]["a.py"]["state"] == "overlay_ready"


def test_normalize_dirty_path_keeps_dot_directories():
    """`.github/a.py` and `github/a.py` are different files.

    `lstrip("./")` stripped every leading dot and slash, so both paths
    collapsed to the same ledger key and one file's update was lost.
    """
    from pipeline.dirty_ledger import normalize_dirty_path

    assert normalize_dirty_path(".github/a.py") == ".github/a.py"
    assert normalize_dirty_path("github/a.py") == "github/a.py"
    assert normalize_dirty_path("./.github/a.py") == ".github/a.py"
    assert normalize_dirty_path("././src/a.py") == "src/a.py"
    assert normalize_dirty_path("/src/a.py") == "src/a.py"
    assert normalize_dirty_path(".hidden/a.py") == ".hidden/a.py"
    assert normalize_dirty_path("../outside.py") == "../outside.py"
    assert normalize_dirty_path(r".github\a.py") == ".github/a.py"

    ledger = DirtyLedger()
    ledger.mark([".github/a.py", "github/a.py"], reason="write", now=0.0)
    assert set(ledger.snapshot()["paths"]) == {".github/a.py", "github/a.py"}


def test_path_normalizers_keep_dot_directories():
    """The same lstrip bug lived in the retrieval/context normalizers."""
    from conductor.graphify_retriever import normalize_file
    from pipeline.context_nav import norm
    from pipeline.map_v3_helpers import _norm

    for fn in (normalize_file, norm, _norm):
        assert fn(".github/a.py") == ".github/a.py"
        assert fn("./.github/a.py") == ".github/a.py"
        assert fn("./src/a.py") == "src/a.py"
        assert fn("/src/a.py") == "src/a.py"
