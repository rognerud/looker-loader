"""Property graph -> LookML, against newsroom_graph's captured definition (no network)."""

import copy
import json
import pathlib

import lkml
import pytest
import yaml

from looker_loader.generator.graph import GraphGenerationError, GraphLookmlGenerator, snake
from looker_loader.models.config import Graph
from looker_loader.models.graph import ExpandColumn, GraphDefinition, GraphMetadata
from looker_loader.models.recipe import CookBook
from looker_loader.tools.recipe_mixer import RecipeMixer

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
GRAPH = FIXTURES / "graph" / "newsroom_graph"

GRAPH_CONFIG = {
    "project_id": "tv2-personal-gisle-rognerud",
    "dataset_id": "newsroom_dev",
    "graph_id": "newsroom_graph",
    "graph_constant": "newsroom_graph",
    "timezone": "Europe/Oslo",
    "config": {"prefix_views": "graph_"},
    "explores": [{"name": "saga_story", "root": "SagaInstance", "label": "Saga Story (graph)"}],
    "nodes": {
        "ArticleDailyMetrics": {"view_name": "graph_article_metrics"},
        "RunlogSegment": {"window_days": 30},
    },
}


def load_definition() -> dict:
    return {
        "metadata": json.loads((GRAPH / "metadata.json").read_text()),
        "expand": {p.stem.removeprefix("expand_"): json.loads(p.read_text())["fields"]
                   for p in GRAPH.glob("expand_*.json")},
        "tables": json.loads((GRAPH / "tables.json").read_text()),
    }


def make_generator(definition: dict = None, **overrides) -> GraphLookmlGenerator:
    raw = definition or load_definition()
    model = GraphDefinition(
        metadata=GraphMetadata(**raw["metadata"]),
        expand={k: [ExpandColumn(**f) for f in v] for k, v in raw["expand"].items()},
        tables=raw["tables"],
    )
    config = {**copy.deepcopy(GRAPH_CONFIG), **overrides}
    cookbook = CookBook(**yaml.safe_load((FIXTURES / "basic" / "loader_recipe.yml").read_text()))
    return GraphLookmlGenerator(Graph(**config), model, RecipeMixer(cookbook))


@pytest.fixture(scope="module")
def generated():
    generator = make_generator()
    files = generator.generate()
    parsed = {path: lkml.load(contents) for path, contents in files.items()}
    return generator, files, parsed


def view(parsed, name):
    return parsed[f"views/{name}.view.lkml"]["views"][0]


def explore(parsed, name="saga_story"):
    explores = parsed["explores/newsroom_graph.explore.lkml"]["explores"]
    return next(e for e in explores if e["name"] == name)


def join(parsed, name):
    return next(j for j in explore(parsed)["joins"] if j["name"] == name)


def test_roots_are_nodes_no_other_expansion_reaches(generated):
    generator, _, _ = generated
    assert generator.roots == ["SagaInstance", "RunlogSegment", "PlayViewing", "ArticleDailyMetrics"]


def test_files(generated):
    _, files, _ = generated
    assert sorted(files) == [
        "explores/newsroom_graph.explore.lkml",
        "views/graph_article_metrics.view.lkml",
        "views/graph_asset_fields.view.lkml",
        "views/graph_play_viewing.view.lkml",
        "views/graph_runlog_segment.view.lkml",
        "views/graph_saga_instance.view.lkml",
    ]


def test_views_read_graph_expand_through_the_constant(generated):
    _, _, parsed = generated
    assert view(parsed, "graph_play_viewing")["sql_table_name"] == \
        "GRAPH_EXPAND('@{newsroom_graph}', start_node => 'PlayViewing')"


def test_shared_node_is_an_extension_view(generated):
    _, files, parsed = generated
    asset = view(parsed, "graph_asset_fields")
    assert asset["extension"] == "required"
    assert "sql_table_name" not in asset
    for name in ("graph_saga_instance", "graph_play_viewing", "graph_runlog_segment"):
        assert view(parsed, name)["extends__all"] == [["graph_asset_fields"]]
        assert files[f"views/{name}.view.lkml"].count('include: "/views/graph_asset_fields.view.lkml"') == 1
    assert "extends__all" not in view(parsed, "graph_article_metrics")


def test_reproduces_the_hand_written_joins(generated):
    _, _, parsed = generated
    e = explore(parsed)
    assert e["view_name"] == "graph_saga_instance"
    assert {j["name"] for j in e["joins"]} == {"graph_article_metrics", "graph_play_viewing", "graph_runlog_segment"}

    # a) unfollowed edge PUBLISHED_AS: instance's CAM_ARTICLE id = the article's external id
    assert join(parsed, "graph_article_metrics")["sql_on"].startswith(
        "${graph_saga_instance.cam_article_tv2_id} = ${graph_article_metrics.article_external_id}")
    # a) unfollowed edge TRANSMITTED_AS
    assert join(parsed, "graph_runlog_segment")["sql_on"].startswith(
        "${graph_saga_instance.saga_instance_asset_tv2_id} = ${graph_runlog_segment.runlog_segment_asset_tv2_id}")
    # b) both reach Asset: foreign keys, never Asset's own (NULL-able) key
    on = join(parsed, "graph_play_viewing")["sql_on"]
    assert on.startswith(
        "${graph_saga_instance.saga_instance_asset_tv2_id} = ${graph_play_viewing.play_viewing_asset_tv2_id}")
    assert "asset_tv2_id}" not in on.replace("saga_instance_asset_tv2_id}", "").replace("play_viewing_asset_tv2_id}", "")

    for j in e["joins"]:
        assert j["type"] == "left_outer"
        assert j["relationship"] == "one_to_many"


def test_joins_hide_fields_an_earlier_view_provides(generated):
    _, _, parsed = generated
    assert join(parsed, "graph_play_viewing")["fields"] == ["graph_play_viewing.play_viewing*"]
    assert join(parsed, "graph_runlog_segment")["fields"] == ["graph_runlog_segment.runlog_segment*"]
    # article metrics reach nothing the explore already has
    assert "fields" not in join(parsed, "graph_article_metrics")


def test_every_join_to_a_partitioned_table_is_guarded(generated):
    generator, _, parsed = generated
    partitioned = {v.name: v.partition for v in generator.views.values() if v.partition}
    assert set(partitioned) == {"graph_play_viewing", "graph_runlog_segment", "graph_article_metrics"}
    for j in explore(parsed)["joins"]:
        group = partitioned[j["name"]][0]
        assert f"{{% unless {j['name']}.{group}_date._is_filtered" in j["sql_on"] or \
            f"{j['name']}.{group}_date._is_filtered" in j["sql_on"]
        assert "{% endunless %}" in j["sql_on"]
    assert "INTERVAL 7 DAY" in join(parsed, "graph_play_viewing")["sql_on"]
    assert "INTERVAL 30 DAY" in join(parsed, "graph_runlog_segment")["sql_on"]
    assert "CURRENT_DATE('Europe/Oslo')" in join(parsed, "graph_play_viewing")["sql_on"]


def test_partitioned_root_gets_always_filter():
    generator = make_generator(explores=[{"name": "play", "root": "PlayViewing"}])
    parsed = lkml.load(generator.generate()["explores/newsroom_graph.explore.lkml"])
    e = parsed["explores"][0]
    assert e["always_filter"] == {"filters__all": [[{"graph_play_viewing.measure_date": "7 days"}]]}


def test_graph_measures_are_agg_and_never_dimensions(generated):
    generator, _, parsed = generated
    for v in generator.views.values():
        lookml = view(parsed, v.name)
        measure_columns = {c.column.name for c in generator._columns_of(v) if c.column.is_measure}
        agg = [m for m in lookml.get("measures", []) if m["sql"].startswith("AGG(")]
        assert {m["sql"][len("AGG(${TABLE}."):-1] for m in agg} == measure_columns
        assert all(m["type"] == "number" for m in agg)
        for d in lookml.get("dimensions", []) + lookml.get("dimension_groups", []):
            assert not any(d["sql"].endswith(f".{c}") for c in measure_columns), d["name"]


def test_measure_descriptions_are_unwrapped(generated):
    _, _, parsed = generated
    total_views = next(m for m in view(parsed, "graph_article_metrics")["measures"] if m["name"] == "total_views")
    assert total_views["description"].startswith("Measure: total page and screen views")


def test_composite_key_becomes_a_hidden_concatenated_key(generated):
    _, _, parsed = generated
    pk = [d for d in view(parsed, "graph_article_metrics")["dimensions"] if d.get("primary_key") == "yes"]
    assert len(pk) == 1
    assert pk[0]["name"] == "article_daily_metrics_key"
    assert pk[0]["hidden"] == "yes"
    assert "ArticleDailyMetrics_measure_date" in pk[0]["sql"]
    assert "ArticleDailyMetrics_article_key" in pk[0]["sql"]


def test_one_primary_key_per_root_view(generated):
    generator, _, parsed = generated
    for v in generator.views.values():
        if v.start is None:
            continue
        lookml = view(parsed, v.name)
        assert sum(d.get("primary_key") == "yes" for d in lookml.get("dimensions", [])) == 1, v.name


def test_start_node_field_that_clashes_gets_the_node_prefix(generated):
    _, _, parsed = generated
    names = {d["name"] for d in view(parsed, "graph_saga_instance")["dimensions"]}
    # SagaInstance.asset_tv2_id would clash with Asset.tv2_id (asset_tv2_id from graph_asset_fields)
    assert "saga_instance_asset_tv2_id" in names
    assert "asset_tv2_id" not in names
    assert "title" in names  # SagaInstance's own field, unprefixed
    assert "saga_story_title" in names  # reached node, prefixed


def test_repeated_columns_are_left_out(generated):
    _, files, _ = generated
    assert "${TABLE}.SagaInstance_related_tv2_entities" not in files["views/graph_saga_instance.view.lkml"]
    assert "${TABLE}.Asset_tags_array" not in files["views/graph_asset_fields.view.lkml"]


def test_struct_columns_become_one_field_per_subfield(generated):
    _, _, parsed = generated
    dims = {d["name"]: d for d in view(parsed, "graph_saga_instance")["dimensions"]}
    assert dims["assigned_members_member_id"]["sql"] == "${TABLE}.SagaInstance_assigned_members.member_id"
    assert "group_label" not in dims["assigned_members_type"]
    assert dims["saga_story_assigned_members_member_id"]["sql"] == "${TABLE}.SagaStory_assigned_members.member_id"
    assert "assigned_members" not in dims


def test_reached_nodes_get_their_own_view_label(generated):
    _, _, parsed = generated
    dims = {d["name"]: d for d in view(parsed, "graph_saga_instance")["dimensions"]}
    assert dims["saga_story_title"]["view_label"] == "Saga Story"
    assert "view_label" not in dims["title"]


def test_sets_list_each_nodes_fields(generated):
    _, _, parsed = generated
    sets = {s["name"]: s["fields"] for s in view(parsed, "graph_play_viewing")["sets"]}
    assert set(sets) == {"play_viewing"}
    assert "total_playing_time_min" in sets["play_viewing"]
    assert "measure_raw" in sets["play_viewing"]


def test_fails_when_a_partitioned_view_cant_be_guarded():
    raw = load_definition()
    play = next(n for n in raw["metadata"]["nodeTables"] if n["name"] == "PlayViewing")
    for label in play["labelAndProperties"]:
        label["properties"] = [p for p in label["properties"] if p["name"] != "measure_date"]
    raw["expand"]["PlayViewing"] = [c for c in raw["expand"]["PlayViewing"] if c["name"] != "PlayViewing_measure_date"]
    with pytest.raises(GraphGenerationError, match="partitioned on measure_date"):
        make_generator(raw).generate()


def test_explore_root_must_be_a_root_node():
    with pytest.raises(GraphGenerationError, match="isn't a root node"):
        make_generator(explores=[{"name": "x", "root": "Asset"}]).generate()


def test_explore_joins_must_be_root_nodes():
    with pytest.raises(GraphGenerationError, match="aren't other root nodes"):
        make_generator(explores=[{"name": "x", "root": "SagaInstance", "joins": ["Asset"]}]).generate()


def test_explore_joins_limits_the_joins():
    generator = make_generator(explores=[{"name": "x", "root": "SagaInstance", "joins": ["PlayViewing"]}])
    parsed = lkml.load(generator.generate()["explores/newsroom_graph.explore.lkml"])
    assert [j["name"] for j in parsed["explores"][0]["joins"]] == ["graph_play_viewing"]
    assert parsed["includes"] == ["/views/graph_saga_instance.view.lkml", "/views/graph_play_viewing.view.lkml"]


def test_unknown_node_override_is_ignored(caplog):
    files = make_generator(nodes={"Nope": {"view_name": "x"}}).generate()
    assert "views/graph_saga_instance.view.lkml" in files
    assert "Nope" in caplog.text


def test_without_explores_one_explore_for_the_graph():
    generator = make_generator(explores=[], nodes={})
    parsed = lkml.load(generator.generate()["explores/newsroom_graph.explore.lkml"])
    assert len(parsed["explores"]) == 1
    e = parsed["explores"][0]
    assert e["name"] == "newsroom_graph"
    assert e["label"] == "Newsroom Graph"
    # SagaInstance: every other root view joins straight to it
    assert e["view_name"] == "graph_saga_instance"
    assert {j["name"] for j in e["joins"]} == {
        "graph_runlog_segment", "graph_play_viewing", "graph_article_daily_metrics"}
    assert "always_filter" not in e


def test_stale_generated_files_are_removed(tmp_path):
    generator = make_generator()
    files = generator.generate()
    (tmp_path / "views").mkdir()
    (tmp_path / "explores").mkdir()
    (tmp_path / "views" / "graph_gone.view.lkml").write_text(generator.header + "\nview: graph_gone {}\n")
    (tmp_path / "views" / "hand_written.view.lkml").write_text("view: hand_written {}\n")
    (tmp_path / "views" / "graph_saga_instance.view.lkml").write_text(files["views/graph_saga_instance.view.lkml"])
    removed = generator.remove_stale_files(str(tmp_path), keep=set(files))
    assert removed == ["views/graph_gone.view.lkml"]
    assert (tmp_path / "views" / "hand_written.view.lkml").exists()
    assert (tmp_path / "views" / "graph_saga_instance.view.lkml").exists()


def test_literal_graph_name_without_constant():
    generator = make_generator(graph_constant=None)
    files = generator.generate()
    assert "GRAPH_EXPAND('tv2-personal-gisle-rognerud.newsroom_dev.newsroom_graph', start_node => 'SagaInstance')" \
        in files["views/graph_saga_instance.view.lkml"]


def test_snake():
    assert snake("ArticleDailyMetrics") == "article_daily_metrics"
    assert snake("Asset") == "asset"


def test_lexicanum_sets_dimension_and_measure_attributes():
    from looker_loader.models.lex import Lex

    generator = make_generator()
    generator.lexicanum = Lex({
        "user_id": {"label": "User ID"},
        "distinct_users": {"label": "Users", "value_format_name": "decimal_0", "hidden": True},
    })
    generator.mixer.lexicanum = generator.lexicanum
    contents = generator.generate()["views/graph_play_viewing.view.lkml"]
    lookml = lkml.load(contents)["views"][0]
    user_id = next(d for d in lookml["dimensions"] if d["name"] == "user_id")
    assert user_id["label"] == "User ID"
    users = next(m for m in lookml["measures"] if m["name"] == "distinct_users")
    assert users["label"] == "Users"
    assert users["value_format_name"] == "decimal_0"
    assert users["hidden"] == "yes"
    assert "LookerValueFormatName" not in contents
    assert "True" not in contents


def test_cli_collects_graph_fields_into_the_lexicanum(tmp_path, monkeypatch):
    from looker_loader.cli import Cli

    monkeypatch.setattr("sys.argv", ["looker_loader"])
    monkeypatch.chdir(tmp_path)
    generator = make_generator()
    cli = Cli()
    cli.schemas = []
    cli._load_lexicanum(extra_tables=generator.database_tables(), extra_names=generator.measure_names())
    entries = yaml.safe_load((tmp_path / "lexicanum.yml").read_text())
    assert "user_id" in entries
    assert "saga_story_title" in entries
    assert "distinct_users" in entries
    assert "asset_total_tmin_tsr" in entries


# ---- edge tables of their own (many-to-many) ------------------------------------------------------
#
# The captured graph has no such edge, so these tests add one: SagaRundown (a rundown, with its
# program asset through RUNDOWN_ASSET), the many-to-many CONTRIBUTES_TO between instances and
# rundowns on a table of its own, and RUNDOWN_TRANSMITTED_AS from the rundown's asset to the runlog.

_DATASET = {"projectId": "tv2-personal-gisle-rognerud", "datasetId": "newsroom_dev"}


def _prop(name, kind="STRING"):
    return {"dataType": {"typeKind": kind}, "expression": name, "info": {"description": name}, "name": name}


def _ref(node, edge_columns, node_columns):
    return {"edgeTableColumns": edge_columns, "nodeTable": node, "nodeTableColumns": node_columns}


def _edge(name, table, key, source, destination):
    return {"dataSourceTable": {**_DATASET, "tableId": table}, "keyColumns": key, "name": name,
            "labelAndProperties": [{"label": name, "info": {"description": name}}],
            "sourceNodeReference": source, "destinationNodeReference": destination}


def rundown_definition() -> dict:
    raw = load_definition()
    metadata = raw["metadata"]
    props = [("saga_rundown_id", "STRING"), ("updated_at", "TIMESTAMP"), ("asset_tv2_id", "STRING")]
    metadata["nodeTables"].insert(2, {
        "dataSourceTable": {**_DATASET, "tableId": "saga_rundown"}, "keyColumns": ["saga_rundown_id"],
        "name": "SagaRundown",
        "labelAndProperties": [{"label": "SagaRundown", "info": {"description": "A rundown."},
                                "properties": [_prop(p, t) for p, t in props]}]})
    asset_columns = [f for f in raw["expand"]["Asset"] if f["name"].startswith("Asset_")]
    raw["expand"]["SagaRundown"] = [{"name": f"SagaRundown_{p}", "type": t, "mode": "NULLABLE"}
                                    for p, t in props] + asset_columns
    for table in ("saga_rundown", "saga_rundown_instance"):
        raw["tables"][f"tv2-personal-gisle-rognerud.newsroom_dev.{table}"] = {
            "tableReference": {**_DATASET, "tableId": table}}
    edges = metadata["edgeTables"]
    i = next(k for k, e in enumerate(edges) if e["name"] == "TRANSMITTED_AS")
    rundown_transmitted = copy.deepcopy(edges[i])
    rundown_transmitted["name"] = "RUNDOWN_TRANSMITTED_AS"
    rundown_transmitted["sourceNodeReference"] = _ref("SagaRundown", ["asset_tv2_id"], ["asset_tv2_id"])
    edges.insert(i + 1, rundown_transmitted)
    edges[i:i] = [
        _edge("CONTRIBUTES_TO", "saga_rundown_instance", ["saga_rundown_id", "saga_instance_id"],
              _ref("SagaInstance", ["saga_instance_id"], ["saga_instance_id"]),
              _ref("SagaRundown", ["saga_rundown_id"], ["saga_rundown_id"])),
        _edge("RUNDOWN_ASSET", "saga_rundown", ["saga_rundown_id"],
              _ref("SagaRundown", ["saga_rundown_id"], ["saga_rundown_id"]),
              _ref("Asset", ["asset_tv2_id"], ["tv2_id"])),
    ]
    return raw


def generate_rundowns(explores):
    generator = make_generator(rundown_definition(), explores=explores)
    files = generator.generate()
    return generator, files, {path: lkml.load(contents) for path, contents in files.items()}


_MAIN = {"name": "saga_story", "root": "SagaInstance", "label": "Saga Story (graph)",
         "joins": ["RunlogSegment", "PlayViewing", "ArticleDailyMetrics"]}
_RUNDOWNS = {"name": "story_rundowns", "root": "SagaInstance", "joins": ["SagaRundown"]}


def test_edge_table_of_its_own_gets_a_plain_view():
    generator, _, parsed = generate_rundowns([_MAIN])
    assert "SagaRundown" in generator.roots
    edge = view(parsed, "graph_contributes_to")
    assert edge["sql_table_name"] == "`tv2-personal-gisle-rognerud.newsroom_dev.saga_rundown_instance`"
    dims = {d["name"]: d for d in edge["dimensions"]}
    assert set(dims) == {"contributes_to_key", "saga_rundown_id", "saga_instance_id"}
    assert all(d["hidden"] == "yes" for d in dims.values())
    assert dims["contributes_to_key"]["primary_key"] == "yes"
    assert dims["saga_instance_id"]["sql"] == "${TABLE}.saga_instance_id"
    # Edges stored on a node's table get no view.
    assert "views/graph_rundown_asset.view.lkml" not in parsed


def test_explore_joins_through_an_edge_table_of_its_own():
    _, _, parsed = generate_rundowns([_MAIN, _RUNDOWNS])
    joins = explore(parsed, "story_rundowns")["joins"]
    assert [j["name"] for j in joins] == ["graph_contributes_to", "graph_saga_rundown"]
    edge, rundown = joins
    assert edge["relationship"] == "one_to_many"
    assert edge["sql_on"] == "${graph_saga_instance.saga_instance_id} = ${graph_contributes_to.saga_instance_id}"
    assert rundown["relationship"] == "many_to_one"
    assert rundown["sql_on"] == "${graph_contributes_to.saga_rundown_id} = ${graph_saga_rundown.saga_rundown_id}"
    includes = parsed["explores/newsroom_graph.explore.lkml"]["includes"]
    assert "/views/graph_contributes_to.view.lkml" in includes


def test_edge_goes_before_a_node_both_views_reach():
    # The instance and the rundown both reach Asset (INSTANCE_ASSET, RUNDOWN_ASSET); joining them
    # on it would match a rundown to an instance with the same asset, not the instances in it.
    _, _, parsed = generate_rundowns([_RUNDOWNS])
    sql = " ".join(j["sql_on"] for j in explore(parsed, "story_rundowns")["joins"])
    assert "asset_tv2_id" not in sql


def test_listed_joins_leave_the_edge_out_of_other_explores():
    before = {p: lkml.load(c) for p, c in make_generator(explores=[_MAIN]).generate().items()}
    _, _, after = generate_rundowns([_MAIN])
    assert explore(after)["joins"] == explore(before)["joins"]
    includes = after["explores/newsroom_graph.explore.lkml"]["includes"]
    assert "/views/graph_contributes_to.view.lkml" not in includes


def test_dimensions_only_have_the_group_label_their_recipe_gives(generated):
    _, _, parsed = generated
    v = view(parsed, "graph_saga_instance")
    dims = {d["name"]: d for d in v["dimensions"]}
    assert "group_label" not in dims["title"] and "group_label" not in dims["saga_story_title"]
    assert {d["group_label"] for d in v["dimensions"] if "group_label" in d} <= {"Identifiers", "Duration"}
    assert all(m.get("group_label") for m in v.get("measures", []))
