"""The property graph additions must not change what the loader does for plain tables.

tests/fixtures/table_run/{plain,lex}.json is what the loader wrote for a fake two-table dataset
before any graph code existed (generated from the commit before the graph feature, with
tests/fixtures/table_run.py). These tests check that today's code still writes exactly that, with
and without a graph configured next to the tables.
"""

import copy
import json
import pathlib

import pytest
import yaml

from looker_loader.cli import Cli
from looker_loader.models.config import Config
from looker_loader.models.graph import ExpandColumn, GraphDefinition, GraphMetadata
from tests import test_graph
from tests.fixtures.table_run import FIXTURES, lexicanum, run_tables

GOLDEN = FIXTURES / "table_run"
TABLE_FILES = {"ds/orders.view.lkml", "ds/users.view.lkml"}


def golden(name: str) -> dict:
    return json.loads((GOLDEN / f"{name}.json").read_text())


def graph_definition(graph) -> GraphDefinition:
    raw = test_graph.load_definition()
    return GraphDefinition(
        metadata=GraphMetadata(**raw["metadata"]),
        expand={k: [ExpandColumn(**f) for f in v] for k, v in raw["expand"].items()},
        tables=raw["tables"],
    )


@pytest.fixture
def graph_fetch(monkeypatch):
    """Replace the BigQuery fetch of a graph's definition with the captured one. Returns the calls."""
    calls = []

    def fetch(graph, credentials):
        calls.append(graph.graph_id)
        return graph_definition(graph)

    monkeypatch.setattr("looker_loader.cli.fetch_graph", fetch)
    return calls


@pytest.fixture
def no_graph_fetch(monkeypatch):
    def fetch(graph, credentials):
        raise AssertionError("a config without graphs must never fetch a graph")

    monkeypatch.setattr("looker_loader.cli.fetch_graph", fetch)


def graph_config() -> dict:
    return copy.deepcopy(test_graph.GRAPH_CONFIG)


# ---- config ---------------------------------------------------------------------------------------


def test_config_without_graphs_still_parses():
    config = Config(**{"bigquery": [{"project_id": "p", "dataset_id": "d"}]})
    assert config.graphs == []
    assert [b.dataset_id for b in config.bigquery] == ["d"]
    assert config.bigquery[0].config.prefix_views == ""
    assert config.bigquery[0].tables is None


def test_bigquery_entries_are_unchanged_by_a_graph_entry():
    bigquery = [{"project_id": "p", "dataset_id": "d", "tables": ["a"], "config": {"prefix_views": "x_"}}]
    plain = Config(bigquery=bigquery)
    with_graph = Config(bigquery=bigquery, graphs=[graph_config()])
    assert plain.bigquery == with_graph.bigquery
    assert plain.loader == with_graph.loader


# ---- CLI arguments --------------------------------------------------------------------------------


def test_existing_arguments_keep_their_names_and_defaults(monkeypatch):
    monkeypatch.setattr("sys.argv", ["looker_loader"])
    args = Cli().args
    assert (args.table, args.graph, args.config, args.output_dir) == (None, None, ".", None)
    assert (args.lex, args.llm) == (False, False)

    monkeypatch.setattr("sys.argv", ["looker_loader", "-t", "orders", "-o", "somewhere", "--lex"])
    args = Cli().args
    assert (args.table, args.output_dir, args.lex, args.graph) == ("orders", "somewhere", True, None)


# ---- plain table runs are byte-for-byte what they were ----------------------------------------------


def test_tables_only_output_matches_the_pre_graph_golden(tmp_path, monkeypatch, no_graph_fetch):
    files = run_tables(tmp_path, monkeypatch)
    assert files == golden("plain")


def test_tables_only_with_lexicanum_matches_the_pre_graph_golden(tmp_path, monkeypatch, no_graph_fetch):
    expected = golden("lex")
    files = run_tables(tmp_path, monkeypatch, lex=True)
    files["lexicanum.yml"] = (tmp_path / "lexicanum.yml").read_text()
    assert files == expected


def test_empty_graphs_list_changes_nothing(tmp_path, monkeypatch, no_graph_fetch):
    assert run_tables(tmp_path, monkeypatch, graphs=[]) == golden("plain")


# ---- a graph beside the tables adds files and changes none of the table files ------------------------


def test_graph_beside_tables_leaves_every_table_file_identical(tmp_path, monkeypatch, graph_fetch):
    expected = golden("plain")
    files = run_tables(tmp_path, monkeypatch, graphs=[graph_config()])

    assert graph_fetch == ["newsroom_graph"]
    for path, contents in expected.items():
        assert files[path] == contents, f"{path} changed"
    extra = set(files) - set(expected)
    assert extra, "the graph wrote nothing"
    assert all(p.startswith(("views/", "explores/")) for p in extra), extra
    assert not extra & TABLE_FILES


def test_graph_beside_tables_with_lexicanum_keeps_the_table_entries(tmp_path, monkeypatch, graph_fetch):
    expected = golden("lex")
    files = run_tables(tmp_path, monkeypatch, lex=True, graphs=[graph_config()])
    entries = lexicanum(tmp_path)
    before = yaml.safe_load(expected["lexicanum.yml"])

    for path in TABLE_FILES:
        assert files[path] == expected[path], f"{path} changed"
    for name, entry in before.items():
        assert entries[name] == entry, f"lexicanum entry {name} changed"
    # the graph's own fields are added on top
    assert {"user_id", "distinct_users"} <= set(entries) - set(before)


def test_table_files_do_not_depend_on_the_graph_definition(tmp_path, monkeypatch, graph_fetch):
    """A different graph (here: only one explore, other prefix) must not move the table output."""
    other = graph_config()
    other["config"] = {"prefix_views": "other_"}
    other["explores"] = []
    files = run_tables(tmp_path, monkeypatch, graphs=[other])
    for path, contents in golden("plain").items():
        assert files[path] == contents


def test_graph_files_are_not_written_into_the_table_dataset_folders(tmp_path, monkeypatch, graph_fetch):
    files = run_tables(tmp_path, monkeypatch, graphs=[graph_config()])
    assert not [p for p in files if p.startswith("ds/") and p not in TABLE_FILES]


# ---- --graph ----------------------------------------------------------------------------------------


def test_graph_flag_loads_the_graph_and_no_tables(tmp_path, monkeypatch, graph_fetch):
    files = run_tables(tmp_path, monkeypatch, graphs=[graph_config()], argv=["--graph", "newsroom_graph"])
    assert not set(files) & TABLE_FILES
    assert files and all(p.startswith(("views/", "explores/")) for p in files)


def test_unknown_graph_flag_fails_before_writing_anything(tmp_path, monkeypatch, graph_fetch):
    with pytest.raises(ValueError, match="No graph nope"):
        run_tables(tmp_path, monkeypatch, graphs=[graph_config()], argv=["--graph", "nope"])
    assert not (tmp_path / "out").exists()


def test_graph_generation_failure_does_not_hide_table_files_already_written(tmp_path, monkeypatch, graph_fetch):
    """Tables are written before the graph is generated, as before; a broken graph can't corrupt them."""
    broken = graph_config()
    broken["explores"] = [{"name": "bad", "root": "NoSuchNode"}]
    with pytest.raises(Exception):
        run_tables(tmp_path, monkeypatch, graphs=[broken])
    out = pathlib.Path(tmp_path / "out")
    for path in TABLE_FILES:
        assert (out / path).read_text() == golden("plain")[path]
