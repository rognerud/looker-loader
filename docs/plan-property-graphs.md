# Plan: load BigQuery property graphs

Status: looker-loader side implemented 2026-11-25 (user docs: [loader-graphs.md](loader-graphs.md)). The nei-newsroom-looker switch-over isn't done yet.

## Goal

Generate the LookML for a BigQuery property graph from the graph's own definition:
- one view per `GRAPH_EXPAND` start node;
- graph measures as `AGG()` measures;
- explores with the joins between expansions;
- date guards on partitioned tables.

First target: `newsroom_graph` (built by nei-dbt). Its generated LookML replaces the hand-written views in **nei-newsroom-looker**. looker-loader runs there from a local checkout (editable install).

## What BigQuery gives us (checked 2026-11-25)

| Source | Gives | Cost |
|---|---|---|
| `<dataset>.INFORMATION_SCHEMA.PROPERTY_GRAPHS.property_graph_metadata_json` | Node tables (`keyColumns`, `dataSourceTable`, properties with `expression`, `dataType`, `info.description`, `expressionKind: MEASURE`). Edge tables (`sourceNodeReference` / `destinationNodeReference` with `edgeTableColumns` → `nodeTable` + `nodeTableColumns`). | Metadata read, billed at the 10 MB minimum |
| `CALL BQ.SHOW_GRAPH_EXPAND_SCHEMA(graph, start_node, out)` | The exact columns of each expansion: `<Label>_<property>`, type, mode, `is_measure: true`, `description` as double-encoded JSON (`{"description": "..."}`). Many reached-node columns have no description, so fall back to the metadata. | 0 bytes |
| `tables.get` on each node's `dataSourceTable` (already used by the loader) | `timePartitioning.field`, for the cost guards | Free |

The expand schema is the source of truth for columns: it decides which nodes an expansion reaches. GRAPH_EXPAND only follows many-to-one links to a node's KEY, and the generator must not re-derive that rule. The metadata is only for edges, join columns, keys and descriptions.

Both are preview features. Parse them with pydantic `extra="allow"`, and fail loudly on missing keys.

## Config (`loader_config.yml`)

`bigquery:` becomes optional, and a new `graphs:` list is added:

```yaml
config:
  loader:
    output_path: ..
  graphs:
    - project_id: tv2-personal-gisle-rognerud
      dataset_id: newsroom_dev
      graph_id: newsroom_graph
      location: EU
      graph_constant: newsroom_graph   # emit GRAPH_EXPAND('@{newsroom_graph}', ...); omit for a literal name
      timezone: Europe/Oslo
      default_window_days: 7           # default date window on joins to partitioned tables
      config:
        prefix_views: graph_
      explores:
        - name: saga_story
          root: SagaInstance
          label: "Saga Story (graph)"
          description: "..."
      nodes:                           # optional per-label overrides
        ArticleDailyMetrics: { view_name: graph_article_metrics, view_label: "Article Metrics" }
        PlayViewing:         { view_label: "Play Viewing" }
        RunlogSegment:       { view_label: "Transmissions", window_days: 30 }
```

## Generation rules

1. **Views.**
   - A *root* is a start node whose label isn't reached by any other expansion. For newsroom_graph that is SagaInstance, ArticleDailyMetrics, PlayViewing and RunlogSegment, which matches the hand-written views.
   - Each root gets one view: `sql_table_name: GRAPH_EXPAND('@{newsroom_graph}', start_node => '<Label>') ;;`.
2. **Shared nodes.** A node reached by two or more views (Asset) gets one `<prefix><label>_fields` view with `extension: required`, and those views `extends` it. That's today's `graph_asset_fields`, generalised.
3. **Dimensions.**
   - Every non-measure column goes through the existing `DatabaseTable` → `RecipeMixer` → lexicanum path, so recipes and labels apply as they do for tables.
   - The name is the property name. On a clash within a view (`title`, `asset_tv2_id`), it becomes `<snake_label>_<property>`.
   - `group_label` is the humanised label, and `sql` is `${TABLE}.<Label>_<property>`.
   - The primary key comes from the root's `keyColumns`. A composite key becomes a hidden concatenated `primary_key` dimension.
   - REPEATED and RECORD columns are hidden in v1, with no UNNEST joins: UNNEST over GRAPH_EXPAND isn't verified.
4. **Measures.**
   - Every `is_measure` column becomes `measure: <name> { type: number sql: AGG(${TABLE}.<col>) ;; }`, with the description from the graph.
   - Measures bypass the recipe mixer, so no dimension or sum is ever built on a measure column: selecting one outside `AGG()` fails.
   - Lexicanum can still set labels and formats.
5. **Sets.** Each view gets one set per label it holds, for example `saga_instance*` and `asset*`. Joins use them in `fields:`.
6. **Explore joins.** The generator walks breadth-first from the root view. A view is joined on the first rule that connects it to a view already in the explore:
   - **a) Unfollowed edge.** An edge whose source is in one view and whose target is in the other (PUBLISHED_AS, TRANSMITTED_AS).
     - Each edge column maps to the property with the same `expression` on the node stored on the edge's table.
     - Each `nodeTableColumns` entry maps to the referenced node's property.
     - Examples: `${graph_saga_instance.cam_article_tv2_id} = ${graph_article_metrics.article_external_id}` and `${graph_saga_instance.asset_tv2_id} = ${graph_runlog_segment.asset_tv2_id}`.
   - **b) Shared target node.** Both views reach the same node N through followed edges (SagaInstance → Asset ← PlayViewing). The join uses each side's *foreign-key property*, not `N_key`, because `Asset_tv2_id` is NULL when the asset is missing from the OBT. Example: `${graph_saga_instance.asset_tv2_id} = ${graph_play_viewing.asset_tv2_id}`. The property here is `asset_tv2_id`, although the PlayViewing column is `derived_asset_tv2_id`.
   - The join type is `left_outer`.
   - `relationship` is `many_to_one` when the joined side's columns are its root key, and `one_to_many` otherwise.
   - `fields:` leaves out the sets of labels that an earlier view already provides, so Asset fields show once.
   - If no rule connects a view to the explore, the generator logs a warning and skips the view.
7. **Cost guards.** For each view over a partitioned table (`timePartitioning.field` → property):
   - As a join: add `AND ${<view>.<date>_raw} >= DATE_SUB(CURRENT_DATE('Europe/Oslo'), INTERVAL <n> DAY)` to `sql_on`, wrapped in `{% unless ... _is_filtered %}` on its date, week and month timeframes.
   - As the root: add `always_filter` on the date.
   - Generation **fails** if a partitioned view can't be guarded, because its partition column isn't a property. No unguarded join to PlayViewing (2.2 TB) can ever be emitted.
8. **Hand-written extras** live in a separate refinements file in the target repo, which is never generated. One example is the cross-node `rating` ratio (playing time / duration), which can't be one graph measure. Generated files are never edited by hand.

## Changes in looker-loader

| File | Change |
|---|---|
| `models/config.py` | `Graph`, `GraphExplore`, `GraphNodeOverride`. `Config.bigquery` becomes optional, and `graphs` is added. |
| `models/graph.py` (new) | Pydantic models for the metadata JSON and the expand schema, and unwrapping of the double-encoded descriptions. |
| `databases/bigquery/graph.py` (new) | `fetch_graph_metadata`, `fetch_expand_schema(node)` and partitioning lookup. Uses `bigquery.Client(location=...)` with the existing credentials and impersonation. |
| `generator/graph.py` (new) | Rules 1–7: view plan, fields → mixer, measures, sets, joins, guards and explore dicts. |
| `models/looker.py`, `tools/lkml_converter.py` | `extends`, `extension`, `sets` and `always_filter` on views and explores. A file can hold explores only. |
| `cli.py` | Run the graphs after the tables, plus a `--graph <id>` flag to run one graph. |
| `tests/fixtures/graph/newsroom_graph/` | `metadata.json`, `expand_<Label>.json` × 7 and `tables.json`, captured once, so the tests need no network. |
| `tests/test_graph.py` | Root detection. The three hand-written `sql_on`s are reproduced. Every partitioned join is guarded. Measures are `AGG` and never in the mixer. The output parses with `lkml.load`. |
| `docs/loader-graphs.md`, `README.md` | User docs. Bump the version. |

## Changes in nei-newsroom-looker

- Add `loader/loader_config.yml`, `loader/loader_recipe.yml` and `loader/lexicanum.yml`. The lexicanum keeps today's hand-picked labels.
- Run from the local checkout:
  ```sh
  cd loader && uv run --no-project --with-editable ../../looker-loader looker_loader --config . -o ..
  ```
- Output:
  - `views/graph_*.view.lkml` (generated);
  - `explores/newsroom_graph.explore.lkml` (generated);
  - `views/graph_refinements.lkml` (hand-written extras).
- The model stays hand-written (connection, datagroup and cache notes) and only includes the generated files.
- Delete the hand-written views once the generated ones pass the checks below. Field names may change (for example `cop_asset_tv2_id` → `asset_tv2_id`): list them in the PR.
- Update `AGENTS.md` and `README.md`: how to regenerate, and that generated files aren't edited.

## Verification

1. `pytest` in looker-loader. It runs on fixtures only.
2. Generate in nei-newsroom-looker, then diff against the hand-written files: same joins, guards and measures.
3. `bq query --dry_run` on one SELECT per view and on the explore's join SQL. Dry runs read 0 bytes.
4. Owner, in Looker Development Mode:
   - Validate LookML;
   - open `saga_story` and check the SQL.
5. The fan-out check in nei-newsroom-looker's `AGENTS.md` stays manual (it reads 1–2 GB). Run it before trusting the numbers.

## Out of scope for v1

- UNNEST joins on repeated graph properties.
- GQL.
- Edge-table properties: none exist in newsroom_graph.
- Explores chosen without config.
- Generating the model file.
