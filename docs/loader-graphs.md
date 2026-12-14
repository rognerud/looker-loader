# Property graphs

Looker Loader can generate the LookML for a [BigQuery property graph](https://cloud.google.com/bigquery/docs/graph-overview) from the graph's own definition. Views read the graph with `GRAPH_EXPAND`, and graph measures become `AGG()` measures.

## Configuration

Add a `graphs:` list to `loader_config.yml`. `bigquery:` is optional, so a config can hold only graphs.

```yaml
config:
  loader:
    output_path: ..            # the LookML project root: graph files go to <output_path>/<views_path> and /<explores_path>
  graphs:
    - project_id: my-project
      dataset_id: my_dataset
      graph_id: my_graph
      location: EU             # the dataset's location
      graph_constant: my_graph # optional: GRAPH_EXPAND('@{my_graph}', ...) instead of the literal name
      timezone: Europe/Oslo    # optional: CURRENT_DATE(<tz>) in default date windows
      default_window_days: 7
      config:                  # the same settings as a bigquery entry's config: prefix_views, apply_recipe, ...
        prefix_views: graph_
      explores:                # optional: default is one explore for the whole graph (see below)
        - name: saga_story
          root: SagaInstance   # the explore's base: a root node (see below)
          label: Saga Story
          joins: [PlayViewing] # optional: default is every root view the graph connects
      nodes:                   # optional, keyed by node table name
        RunlogSegment:
          view_name: graph_transmissions
          view_label: Transmissions
          field_prefix: transmission
          group_label: Transmission
          window_days: 30
```

Run it with the other configs, or only the graph:

```bash
uv run looker_loader --config . --graph my_graph
```

## What gets generated

| File | Contents |
|---|---|
| `views/<view>.view.lkml` | One view per root node: `sql_table_name: GRAPH_EXPAND(...)`. |
| `views/<prefix><node>_fields.view.lkml` | One `extension: required` view per node that two or more root views reach. Those views extend it. |
| `explores/<graph_id>.explore.lkml` | The configured explores, with includes for their views. Without `explores:`, one explore named after the graph. |

The model file isn't generated. Write the model by hand, with its `connection:` and an include of the explore file.

### Views

- **Root nodes.** `GRAPH_EXPAND` from a start node follows many-to-one links to other nodes' keys. A root is a node that no other node's expansion reaches, and each root gets one view.
- **Dimensions** come from the expansion's non-measure columns. They go through the recipes and the lexicanum like table columns.
  - Names are the property name for the view's start node, and `<node>_<property>` for nodes the expansion reaches. `field_prefix` changes the prefix.
  - A start node's field that clashes with a reached node's field gets the start node's prefix.
  - Dimensions have no default `group_label`, as in the table loader: it comes from their recipe, lexicanum or a node override. Measures' `group_label` is the node name. A reached node's fields also get a field-level `view_label` (the node's `view_label` override, else its name), so each node is its own heading in the explore's field picker although the expansion is one table. The start node's fields keep the view's label.
- **Primary key:** the start node's key. A composite key becomes a hidden concatenated `<node>_key`.
- **Measures:** each graph measure becomes `type: number` with `sql: AGG(${TABLE}.<column>)`. A measure column can't be read outside `AGG()`, so recipes never see it. The lexicanum can set labels and formats.
- **Sets:** each view has one set per node, which joins use in `fields:`.
- **Left out:** REPEATED and STRUCT columns (no UNNEST over `GRAPH_EXPAND` yet).
- **Edge tables of their own.** An edge whose table isn't one of its nodes' tables (a many-to-many link, one row per pair) gets a plain view over that table, named after the edge (`views/<edge>.view.lkml`). It has hidden dimensions for its key and link columns, and a primary key (a hidden `<edge>_key` for a composite key). `GRAPH_EXPAND` can't start from an edge, and doesn't follow such an edge from a node, so this view is how an explore gets across it.

### Explores

With no `explores:` in the config, the graph gets one explore, named and labelled after `graph_id`, that joins every root view the graph connects. Its base is the root view the most other root views join to directly. A tie goes to a view over an unpartitioned table, so the explore has no `always_filter`, then to the first node in the graph's definition. The run logs which root it picked: a graph change can move the base.

List `explores:` to name them yourself, pick the base, limit the joins or have more than one.

### Joins

Starting from the explore's root, a view is joined on the first rule that connects it:
1. **An edge `GRAPH_EXPAND` doesn't follow**, because its target isn't the node's key. The edge's columns equal the referenced node's columns.
2. **An edge table of its own** between a node of a joined view and a node of the new view. Two joins: the edge's view to the joined view on that end's columns (`one_to_many`), then the new view to the edge's view on the other end's columns. An edge view is joined once per explore, and included with it.
3. **A node both views reach.** Each side's foreign key to that node, not the node's own key column, which is NULL when the node's row is missing.

An edge between the two views (1, 2) goes before a node they both happen to reach (3). For example, an instance and a rundown can both reach an asset, but the instances in a rundown are the ones its many-to-many edge links, not the ones with the same asset.

Joins are `left_outer`, with `fields:` hiding nodes an earlier view already shows. If nothing connects a view, it is skipped with a warning (an error if it's listed in `joins:`).

### Cost guards

The generator reads each node table's time partitioning:
- **Joined views** over a partitioned table get a default window in `sql_on` (`window_days`, else `default_window_days`), unless the user filters on that date.
- **An explore's base** over a partitioned table gets `always_filter` on the date.
- **Generation fails** if a partitioned node's partition column isn't a property of the node, since no guard could be added.

## Costs and limits

- Fetching a graph runs:
  - one `INFORMATION_SCHEMA.PROPERTY_GRAPHS` query (billed at the 10 MB minimum);
  - one `BQ.SHOW_GRAPH_EXPAND_SCHEMA` call per node (reads no data);
  - one `tables.get` per input table (free).
- **Grouping limit:** a query with `AGG()` measures can group by at most 50 keys.
- **Preview features:** property graphs, graph measures and both metadata sources are BigQuery preview features.
