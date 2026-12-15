"""Generator instructions set in property extensions: HLL sketches and measures across nodes.

The recorded newsroom_graph fixture predates `extensions`, so each test injects them into a copy.
ASSUMED_SHAPE is a guess at how BigQuery returns OPTIONS(extensions=[(k, v)]) in
PROPERTY_GRAPHS.property_graph_metadata_json: it is not confirmed. Only
GraphProperty.extensions reads it, so a different real shape is a one-place fix.

The syntax (keys are namespaced so other readers of the graph don't clash):
  ("looker_loader.hll", "<measure name>")     on a BYTES property: HLL sketch -> HLL_COUNT.MERGE measure
  ("looker_loader.derived", "<name> = <sql>")  on any property: measure across nodes, {Node.property} inputs
"""

import copy

import lkml
import pytest

from looker_loader.generator.graph import GraphGenerationError
from looker_loader.models.graph import GraphProperty
from tests.test_graph import load_definition, make_generator, view

HLL = "looker_loader.hll"
DERIVED = "looker_loader.derived"
RATING = "rating = SAFE_DIVIDE({PlayViewing.total_playing_time_min}, {Asset.total_duration_min})"


def assumed_shape(*pairs):
    """ASSUMED_SHAPE: info.extensions as a list of {key, value} objects"""
    return [{"key": k, "value": v} for k, v in pairs]


def node_property(raw, node, name):
    table = next(n for n in raw["metadata"]["nodeTables"] if n["name"] == node)
    return next(p for p in table["labelAndProperties"][0]["properties"] if p["name"] == name)


def with_extensions(node, prop, *pairs):
    raw = copy.deepcopy(load_definition())
    node_property(raw, node, prop).setdefault("info", {})["extensions"] = assumed_shape(*pairs)
    return raw


def with_sketch(raw, extensions=((HLL, "reach"),), sql_type="BYTES"):
    """A BYTES property `user_sketch` on PlayViewing, in the metadata and in the expansions that reach it"""
    table = next(n for n in raw["metadata"]["nodeTables"] if n["name"] == "PlayViewing")
    table["labelAndProperties"][0]["properties"].append({
        "name": "user_sketch",
        "expression": "hll_user_sketch",
        "dataType": {"typeKind": sql_type},
        "info": {"description": "HLL++ sketch of user ids.", "extensions": assumed_shape(*extensions)},
    })
    for columns in raw["expand"].values():
        if any(c["name"].startswith("PlayViewing_") for c in columns):
            columns.append({"name": "PlayViewing_user_sketch", "type": sql_type, "mode": "NULLABLE",
                            "description": '{"description":"HLL++ sketch of user ids."}'})
    return raw


def generate(raw):
    generator = make_generator(raw)
    files = generator.generate()
    return generator, {path: lkml.load(contents) for path, contents in files.items()}


def measure(parsed, view_name, name):
    return next((m for m in view(parsed, view_name).get("measures", []) if m["name"] == name), None)


# ---- reading extensions --------------------------------------------------------------------


@pytest.mark.parametrize("raw", [
    [["k", "v"], ["k", "w"]],
    [{"key": "k", "value": "v"}, {"key": "k", "value": "w"}],
    [{"_field_1": "k", "_field_2": "v"}, {"_field_1": "k", "_field_2": "w"}],
    '[["k", "v"], ["k", "w"]]',
])
def test_extensions_are_read_from_several_json_shapes(raw):
    prop = GraphProperty(name="x", info={"extensions": raw})
    assert prop.extensions == [("k", "v"), ("k", "w")]
    assert prop.extension_values("k") == ["v", "w"]
    assert prop.extension_values("other") == []


def test_no_extensions_is_an_empty_list():
    assert GraphProperty(name="x").extensions == []
    assert GraphProperty(name="x", info={"description": "d"}).extensions == []


# ---- HLL sketches --------------------------------------------------------------------------


def test_sketch_becomes_a_merge_measure():
    _, parsed = generate(with_sketch(load_definition()))
    reach = measure(parsed, "graph_play_viewing", "reach")
    assert reach["type"] == "number"
    assert reach["sql"] == "HLL_COUNT.MERGE(${TABLE}.PlayViewing_user_sketch)"
    assert reach["description"] == "HLL++ sketch of user ids."


def test_sketch_column_is_never_a_dimension():
    generator, parsed = generate(with_sketch(load_definition()))
    for v in generator.views.values():
        for d in view(parsed, v.name).get("dimensions", []) + view(parsed, v.name).get("dimension_groups", []):
            assert "user_sketch" not in d.get("sql", ""), d["name"]
            assert d["name"] != "user_sketch"


def test_sketch_measure_is_in_its_nodes_set():
    _, parsed = generate(with_sketch(load_definition()))
    sets = {s["name"]: s["fields"] for s in view(parsed, "graph_play_viewing")["sets"]}
    assert "reach" in sets["play_viewing"]


def test_sketch_reached_from_another_root_gets_the_node_prefix():
    raw = with_sketch(load_definition())
    generator, parsed = generate(raw)
    reaching = [v.name for v in generator.views.values()
                if v.start not in (None, "PlayViewing") and "PlayViewing" in v.all_nodes]
    for name in reaching:
        assert measure(parsed, name, "play_viewing_reach")["sql"].startswith("HLL_COUNT.MERGE(")


def test_sketch_names_reach_the_lexicanum():
    generator, _ = generate(with_sketch(load_definition()))
    assert "reach" in generator.measure_names()


def test_sketch_must_be_bytes():
    raw = with_sketch(load_definition(), sql_type="STRING")
    with pytest.raises(GraphGenerationError, match="not BYTES"):
        generate(raw)


def test_sketch_measure_name_must_be_a_name():
    raw = with_sketch(load_definition(), extensions=((HLL, "not a name"),))
    with pytest.raises(GraphGenerationError, match="must be a measure name"):
        generate(raw)


def test_without_extensions_nothing_changes():
    before = make_generator().generate()
    after = make_generator(copy.deepcopy(load_definition())).generate()
    assert before == after


# ---- measures across nodes -----------------------------------------------------------------


def test_derived_measure_references_resolve_to_field_names():
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, RATING))
    _, parsed = generate(raw)
    rating = measure(parsed, "graph_play_viewing", "rating")
    assert rating["type"] == "number"
    assert rating["sql"] == "SAFE_DIVIDE(${total_playing_time_min}, ${asset_total_duration_min})"


def test_derived_measure_is_only_in_root_views_that_reach_all_its_nodes():
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, RATING))
    generator, parsed = generate(raw)
    for v in generator.views.values():
        if v.start is None:
            continue
        has = measure(parsed, v.name, "rating") is not None
        assert has == ({"PlayViewing", "Asset"} <= set(v.all_nodes)), v.name


def test_derived_measure_goes_in_the_declaring_nodes_set():
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, RATING))
    _, parsed = generate(raw)
    sets = {s["name"]: s["fields"] for s in view(parsed, "graph_play_viewing")["sets"]}
    assert "rating" in sets["play_viewing"]


def test_derived_measure_can_use_a_sketch():
    raw = with_sketch(load_definition())
    node_property(raw, "PlayViewing", "total_playing_time_min").setdefault("info", {})["extensions"] = assumed_shape(
        (DERIVED, "minutes_per_reacher = SAFE_DIVIDE({PlayViewing.total_playing_time_min}, {PlayViewing.user_sketch})"))
    _, parsed = generate(raw)
    assert measure(parsed, "graph_play_viewing", "minutes_per_reacher")["sql"] == \
        "SAFE_DIVIDE(${total_playing_time_min}, ${reach})"


def test_derived_measure_takes_lexicanum_attributes():
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, RATING))
    from looker_loader.models.lex import Lex
    generator = make_generator(raw)
    generator.lexicanum = Lex({"rating": {"label": "Rating", "value_format_name": "percent_1"}})
    generator.mixer.lexicanum = generator.lexicanum
    parsed = {p: lkml.load(c) for p, c in generator.generate().items()}
    rating = measure(parsed, "graph_play_viewing", "rating")
    assert rating["label"] == "Rating" and rating["value_format_name"] == "percent_1"


PCT = "rating_pct = SAFE_DIVIDE({PlayViewing.total_playing_time_min}, {Asset.total_duration_min})"


def _with_measure_recipes(raw, recipes, lex=None):
    from looker_loader.models.lex import Lex
    from looker_loader.models.recipe import MeasureRecipe
    generator = make_generator(raw)
    generator.mixer.cookbook.measure_recipes = [MeasureRecipe(**r) for r in recipes]
    if lex:
        generator.lexicanum = Lex(lex)
        generator.mixer.lexicanum = generator.lexicanum
    return {p: lkml.load(c) for p, c in generator.generate().items()}


PCT_RECIPE = {"name": "pct", "filters": {"regex_include": "_pct$"}, "measure": {"value_format": "0.0%"}}


def test_measure_recipe_formats_matching_derived_measures_only():
    parsed = _with_measure_recipes(with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, PCT)),
                                   [PCT_RECIPE])
    assert measure(parsed, "graph_play_viewing", "rating_pct")["value_format"] == "0.0%"
    other = measure(parsed, "graph_play_viewing", "total_playing_time_min")
    assert "value_format" not in other and other["value_format_name"]


def test_measure_recipe_replaces_the_default_value_format_name():
    recipe = {"name": "all", "filters": {"regex_include": "^total_playing_time_min$"},
              "measure": {"value_format": "0.0%"}}
    parsed = _with_measure_recipes(load_definition(), [recipe])
    m = measure(parsed, "graph_play_viewing", "total_playing_time_min")
    assert m["value_format"] == "0.0%" and "value_format_name" not in m


def test_lexicanum_wins_over_a_measure_recipe():
    parsed = _with_measure_recipes(with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, PCT)),
                                   [PCT_RECIPE], {"rating_pct": {"value_format_name": "percent_2"}})
    m = measure(parsed, "graph_play_viewing", "rating_pct")
    assert m["value_format_name"] == "percent_2" and "value_format" not in m


def test_measure_recipe_rejects_filters_other_than_names():
    import pytest
    from looker_loader.models.recipe import MeasureRecipe
    with pytest.raises(ValueError):
        MeasureRecipe(name="x", filters={"types": ["number"]}, measure={"value_format": "0%"})


def test_derived_measure_fails_when_no_root_view_reaches_all_its_nodes():
    spec = "mix = {ArticleDailyMetrics.total_views} + {PlayViewing.total_playing_time_min}"
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, spec))
    with pytest.raises(GraphGenerationError, match="one join path"):
        generate(raw)


def test_derived_measure_fails_on_an_input_that_is_not_aggregated():
    spec = "bad = SAFE_DIVIDE({PlayViewing.total_playing_time_min}, {Asset.title})"
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, spec))
    with pytest.raises(GraphGenerationError, match="neither a graph measure nor a sketch"):
        generate(raw)


def test_derived_measure_fails_on_unknown_node_and_property():
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, "bad = {Nope.x} + 1"))
    with pytest.raises(GraphGenerationError, match="unknown node Nope"):
        generate(raw)
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, "bad = {Asset.nope} + 1"))
    with pytest.raises(GraphGenerationError, match="no property nope"):
        generate(raw)


def test_derived_measure_fails_on_bad_syntax():
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, "{Asset.total_duration_min} * 2"))
    with pytest.raises(GraphGenerationError, match="must be '<name> = <expression>'"):
        generate(raw)
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, "bad = 1 + 1"))
    with pytest.raises(GraphGenerationError, match="references no"):
        generate(raw)


def test_derived_measure_declared_twice_fails():
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, RATING))
    node_property(raw, "Asset", "total_duration_min").setdefault("info", {})["extensions"] = assumed_shape(
        (DERIVED, RATING))
    with pytest.raises(GraphGenerationError, match="declared on"):
        generate(raw)


def test_derived_measure_name_clash_fails():
    spec = "total_playing_time_min = SAFE_DIVIDE({PlayViewing.total_playing_time_min}, 2)"
    raw = with_extensions("PlayViewing", "total_playing_time_min", (DERIVED, spec))
    with pytest.raises(GraphGenerationError, match="defined twice"):
        generate(raw)


# ---- hidden dimensions ---------------------------------------------------------------------

HIDDEN = "looker_loader.hidden"


def play_viewing_dimension(parsed, generator, sql):
    for v in generator.views.values():
        for d in view(parsed, v.name).get("dimensions", []):
            if d.get("sql") == sql:
                return d
    return None


@pytest.mark.parametrize("value", ["yes", "true", "YES"])
def test_hidden_extension_hides_the_dimension(value):
    generator, parsed = generate(with_extensions("PlayViewing", "user_id", (HIDDEN, value)))
    assert play_viewing_dimension(parsed, generator, "${TABLE}.PlayViewing_user_id")["hidden"] == "yes"


def test_dimension_is_visible_without_the_extension_or_with_no():
    generator, parsed = generate(with_extensions("PlayViewing", "user_id", (HIDDEN, "no")))
    assert "hidden" not in play_viewing_dimension(parsed, generator, "${TABLE}.PlayViewing_user_id")


def test_hidden_extension_must_be_yes_or_no():
    with pytest.raises(GraphGenerationError, match="must be yes or no"):
        generate(with_extensions("PlayViewing", "user_id", (HIDDEN, "maybe")))
