"""LookML for a BigQuery property graph, read with GRAPH_EXPAND.

How the graph becomes LookML:
- Views. GRAPH_EXPAND from a start node flattens the graph along the many-to-one links it can
  follow, into <Node>_<property> columns. A *root* is a node no other expansion reaches; each
  root gets one view. Nodes reached by two or more root views (shared nodes) get one
  `extension: required` view that those views extend.
- Dimensions come from the non-measure columns, through the recipe mixer and lexicanum like any
  table. Repeated and struct columns are left out (UNNEST over GRAPH_EXPAND isn't verified).
- Graph measures are `type: number` measures with `sql: AGG(<column>)`. A measure column can't be
  read outside AGG(), so recipes never see them.
- Property extensions (OPTIONS(extensions=[(key, value)])) carry two generator instructions:
  `looker_loader.hll` = <measure name> on a BYTES property: an HLL sketch column. It gets a
  `HLL_COUNT.MERGE` measure and no dimension. `looker_loader.derived` = `<name> = <expression>` on
  any property: a measure across nodes. `{Node.property}` in the expression is a graph measure or a
  sketch. It's added to every root view that reaches all of its nodes, and fails if none does.
  `looker_loader.hidden` = `yes` on a property: its dimension (or dimension group) is `hidden: yes`
  in Looker. For numbers that only feed measures (counts and sums behind a ratio).
- Edge tables of their own (not a node's table, e.g. a many-to-many link) get a plain view over
  the table: GRAPH_EXPAND can't start from an edge, and doesn't follow such an edge from a node.
- Explores: by default one per graph, named after it, based on the root view the most other root
  views join straight to. Explores join root views on the first that connects them:
  a) an edge GRAPH_EXPAND doesn't follow: the edge's columns, as properties of the node stored on
     the edge's table, equal the referenced node's columns;
  c) an edge table of its own: its view is joined to one view on that end's columns, then the
     other view to the edge's view on the other end's columns (two joins);
  b) a node both views reach: each view's foreign key to it, not the node's key column, which is
     NULL when the node's row is missing.
  An edge (a, c) goes before a node both views merely happen to reach (b).
- Views over partitioned tables get a default date window when joined (unless the user filters
  on the date), and `always_filter` when they are an explore's base.
"""

import logging
import pathlib
import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import lkml

from looker_loader.models.config import Graph, GraphExplore, GraphNodeOverride
from looker_loader.models.database import DatabaseTable
from looker_loader.models.graph import ExpandColumn, GraphDefinition, GraphEdgeTable, GraphNodeReference
from looker_loader.models.looker import LookerView
from looker_loader.tools.lkml_converter import fix_multiline_indentation, remove_empty_from_dict


_KEY_ORDER = [
    "includes", "name", "view_name", "extends__all", "extension", "sql_table_name", "primary_key", "hidden",
    "type", "relationship", "view_label", "label", "group_label", "description", "timeframes", "datatype",
    "convert_tz", "value_format_name", "value_format", "always_filter", "fields", "sql_on", "sql",
    "dimensions", "dimension_groups", "measures", "sets", "joins",
]


def _ordered(value):
    """Put LookML keys in a readable order: name and structure first, sql last, children after"""
    if isinstance(value, dict):
        rank = {k: i for i, k in enumerate(_KEY_ORDER)}
        keys = sorted(value, key=lambda k: rank.get(k, rank["sql"] - 0.5))
        return {k: _ordered(value[k]) for k in keys}
    if isinstance(value, list):
        return [_ordered(v) for v in value]
    return value


class GraphGenerationError(Exception):
    """The graph can't be turned into valid, safe LookML"""


def snake(name: str) -> str:
    """SagaInstance -> saga_instance"""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def words(name: str) -> str:
    """SagaInstance -> Saga Instance"""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", name)


EXT_HLL = "looker_loader.hll"
EXT_DERIVED = "looker_loader.derived"
EXT_HIDDEN = "looker_loader.hidden"
_DERIVED_SPEC = re.compile(r"^\s*([A-Za-z_]\w*)\s*=\s*(.+?)\s*$", re.DOTALL)
_DERIVED_REF = re.compile(r"\{(\w+)\.(\w+)\}")

_SKIPPED_TYPES = ("RECORD", "STRUCT")
_MEASURE_FORMATS = {"INTEGER": "decimal_0", "INT64": "decimal_0", "FLOAT": "decimal_1", "FLOAT64": "decimal_1",
                    "NUMERIC": "decimal_1", "BIGNUMERIC": "decimal_1"}
_LEX_MEASURE_KEYS = ("label", "description", "group_label", "value_format_name", "value_format", "hidden", "tags")


def _struct_leaves(data_type: dict, prefix: str = "") -> List[Tuple[str, str, str]]:
    """[(field name suffix, BigQuery type, dotted path)] of a struct's scalar subfields. Arrays are left out."""
    leaves = []
    for f in (data_type.get("structType") or {}).get("fields", []):
        kind = (f.get("type") or {}).get("typeKind", "STRING")
        path = f"{prefix}{f['name']}"
        if kind == "STRUCT":
            leaves += _struct_leaves(f["type"], f"{path}.")
        elif kind != "ARRAY":
            leaves.append((path.replace(".", "_"), kind, path))
    return leaves


@dataclass
class _Column:
    node: str
    prop: str
    column: ExpandColumn


@dataclass
class _View:
    name: str
    start: Optional[str]  # None for a shared-node extension view
    nodes: List[str]  # nodes whose fields this view defines itself, start first
    all_nodes: List[str] = field(default_factory=list)  # including nodes from extended views
    extends: List[str] = field(default_factory=list)
    lookml: dict = field(default_factory=dict)
    # (node, property) -> field reference usable in ${view.ref}
    refs: Dict[Tuple[str, str], str] = field(default_factory=dict)
    # node -> field names, for sets
    node_fields: Dict[str, List[str]] = field(default_factory=dict)
    # partition guard: (dimension group name, timeframes, BigQuery type)
    partition: Optional[Tuple[str, List[str], str]] = None
    # (node, property) -> measure name, for graph measures and sketch measures
    measure_refs: Dict[Tuple[str, str], str] = field(default_factory=dict)


class GraphLookmlGenerator:
    """Generates views and explores for one property graph"""

    def __init__(self, graph: Graph, definition: GraphDefinition, mixer, lexicanum=None):
        self.graph = graph
        self.definition = definition
        self.metadata = definition.metadata
        self.mixer = mixer
        self.lexicanum = lexicanum
        self._node_names = [n.name for n in self.metadata.nodeTables]
        missing = [n for n in self._node_names if n not in definition.expand]
        if missing:
            raise GraphGenerationError(f"no GRAPH_EXPAND schema for node(s) {missing}")
        self._columns = {s: self._split_columns(s) for s in self._node_names}
        self._reach = {s: sorted({c.node for c in cols} - {s}, key=self._node_names.index)
                       for s, cols in self._columns.items()}
        self.roots = [n for n in self._node_names if not any(n in self._reach[s] for s in self._node_names)]
        self.views: Dict[str, _View] = {}
        # Edge tables of their own (not stored on a node's table): edge name -> its view's LookML
        self._own_edges = [e for e in self.metadata.edgeTables if self._owner(e) is None]
        self.edge_views: Dict[str, dict] = {}
        self._tables: Dict[str, DatabaseTable] = {}
        # view name -> field name -> (sql, column)
        self._sql_by_name: Dict[str, Dict[str, Tuple[str, _Column]]] = {}

    # ---- planning ----------------------------------------------------------------------------

    def _split_columns(self, start: str) -> List[_Column]:
        """Assign each GRAPH_EXPAND column to its node by the longest <Node>_ prefix"""
        names = sorted(self._node_names, key=len, reverse=True)
        result = []
        for col in self.definition.expand[start]:
            node = next((n for n in names if col.name.startswith(f"{n}_")), None)
            if node is None:
                raise GraphGenerationError(f"column {col.name} of {start}'s expansion matches no node")
            result.append(_Column(node=node, prop=col.name[len(node) + 1:], column=col))
        return result

    def _override(self, node: str) -> GraphNodeOverride:
        return self.graph.nodes.get(node) or GraphNodeOverride()

    def _view_name(self, node: str, shared: bool = False) -> str:
        override = self._override(node).view_name
        if override:
            return override
        cfg = self.graph.config
        return f"{cfg.prefix_views}{snake(node)}{'_fields' if shared else ''}{cfg.suffix_views}"

    def _field_name(self, node: str, prop: str, start: Optional[str]) -> str:
        prefix = self._override(node).field_prefix
        if prefix is None:
            prefix = "" if node == start else snake(node)
        if not prefix or prop.startswith(f"{prefix}_"):
            return prop
        return f"{prefix}_{prop}"

    def _names(self, view: _View) -> Dict[Tuple[str, str], str]:
        """(node, property) -> field name for the view's own columns.

        A start node's field that clashes with a reached node's field (SagaInstance.asset_tv2_id
        and Asset.tv2_id are both asset_tv2_id) gets the start node's prefix instead.
        """
        names = {(c.node, c.prop): self._field_name(c.node, c.prop, view.start) for c in self._columns_of(view)}
        taken = list(names.values())
        for base in view.extends:
            taken += list(self._names(self.views[base]).values())
        for key, name in names.items():
            node, prop = key
            if taken.count(name) > 1 and node == view.start and self._override(node).field_prefix is None:
                names[key] = f"{snake(node)}_{prop}"
        return names

    def plan(self) -> Dict[str, _View]:
        """Decide the views: one per root, plus one extension view per shared node"""
        unknown = set(self.graph.nodes) - set(self._node_names)
        if unknown:
            logging.warning("nodes: ignoring override(s) for node(s) not in the graph: %s", sorted(unknown))
        shared = [n for n in self._node_names
                  if sum(n in self._reach[r] for r in self.roots) >= 2]
        for node in shared:
            column_sets = {tuple(c.column.name for c in self._columns[r] if c.node == node)
                           for r in self.roots if node in self._reach[r]}
            if len(column_sets) > 1:
                raise GraphGenerationError(f"shared node {node} has different columns in different expansions")
        views = {}
        for node in shared:
            name = self._view_name(node, shared=True)
            views[name] = _View(name=name, start=None, nodes=[node], all_nodes=[node])
        for root in self.roots:
            name = self._view_name(root)
            own = [root] + [n for n in self._reach[root] if n not in shared]
            bases = [self._view_name(n, shared=True) for n in self._reach[root] if n in shared]
            views[name] = _View(name=name, start=root, nodes=own, all_nodes=[root] + self._reach[root],
                                extends=bases)
        self.views = views
        self.edge_views = {}
        for edge in self._own_edges:
            name = self._view_name(edge.name)
            if name in views or any(v["name"] == name for v in self.edge_views.values()):
                raise GraphGenerationError(f"edge {edge.name}'s view name {name} is taken: set a view_name under nodes:")
            self.edge_views[edge.name] = {"name": name}
        return views

    # ---- views -------------------------------------------------------------------------------

    def _columns_of(self, view: _View) -> List[_Column]:
        source = view.start or next(r for r in self.roots if view.nodes[0] in self._reach[r])
        return [c for c in self._columns[source] if c.node in view.nodes]

    def _property(self, node: str, name: str):
        return next((p for p in self.metadata.node(node).properties if p.name == name), None)

    def _is_hidden(self, col: _Column) -> bool:
        """True if the property has looker_loader.hidden = yes (or true)"""
        prop = self._property(col.node, col.prop.split(".")[0])
        values = prop.extension_values(EXT_HIDDEN) if prop else []
        if not values:
            return False
        if values[0].lower() not in ("yes", "true", "no", "false"):
            raise GraphGenerationError(
                f"{col.node}.{col.prop}: {EXT_HIDDEN} must be yes or no, got {values[0]!r}")
        return values[0].lower() in ("yes", "true")

    def _sketch_name(self, col: _Column, view: _View) -> Optional[str]:
        """The measure name if this column is an HLL sketch (BYTES property with looker_loader.hll)"""
        prop = self._property(col.node, col.prop)
        values = prop.extension_values(EXT_HLL) if prop else []
        if not values:
            return None
        if col.column.type.upper() != "BYTES":
            raise GraphGenerationError(
                f"{col.node}.{col.prop} has the {EXT_HLL} extension but is {col.column.type}, not BYTES")
        if not re.fullmatch(r"[A-Za-z_]\w*", values[0]):
            raise GraphGenerationError(f"{col.node}.{col.prop}: {EXT_HLL} must be a measure name, got {values[0]!r}")
        return self._field_name(col.node, values[0], view.start)

    def database_table(self, view: _View) -> DatabaseTable:
        """The view's non-measure columns as a table, for the recipe mixer and lexicanum"""
        if view.name in self._tables:
            return self._tables[view.name]
        fields = []
        sql_by_name = {}
        names = self._names(view)
        for col in self._columns_of(view):
            c = col.column
            if c.is_measure or self._sketch_name(col, view):
                continue
            if (c.mode or "").upper() == "REPEATED":
                logging.debug("Skipping %s: repeated graph columns aren't supported", c.name)
                continue
            name = names[(col.node, col.prop)]
            prop = next((p for p in self.metadata.node(col.node).properties if p.name == col.prop), None)
            description = c.description or (prop.description if prop else None)
            if c.type.upper() in _SKIPPED_TYPES:
                # A struct: one field per subfield, from the graph metadata's struct type.
                for sub_name, sub_type, path in _struct_leaves((prop.dataType or {}) if prop else {}):
                    sub = _Column(node=col.node, prop=f"{col.prop}.{path}",
                                  column=ExpandColumn(name=f"{c.name}.{path}", type=sub_type))
                    field_name = f"{name}_{sub_name}"
                    fields.append({"name": field_name, "type": sub_type, "mode": "NULLABLE",
                                   "description": f"{path} of {col.prop}. {description or ''}".strip()})
                    sql_by_name[field_name] = (f"${{TABLE}}.{c.name}.{path}", sub)
                continue
            fields.append({"name": name, "type": c.type, "mode": c.mode, "description": description})
            sql_by_name[name] = (f"${{TABLE}}.{c.name}", col)
        table = DatabaseTable(name=view.name, fields=fields)
        for f in table.fields:
            f.sql, _ = sql_by_name[f.name]
        self._tables[view.name] = table
        self._sql_by_name[view.name] = sql_by_name
        return table

    def database_tables(self) -> List[DatabaseTable]:
        """All views' tables, for collecting lexicanum entries"""
        if not self.views:
            self.plan()
        return [self.database_table(v) for v in self.views.values()]

    def measure_names(self) -> List[str]:
        """All graph measure field names, for collecting lexicanum entries"""
        if not self.views:
            self.plan()
        names = [self._names(v)[(c.node, c.prop)]
                 for v in self.views.values() for c in self._columns_of(v) if c.column.is_measure]
        names += [self._sketch_name(c, v) for v in self.views.values() for c in self._columns_of(v)
                  if self._sketch_name(c, v)]
        return names

    def _lex(self, name: str) -> dict:
        if self.lexicanum and name in self.lexicanum.root:
            entry = self.lexicanum.root[name].model_dump(exclude_none=True, mode="json")
            return {k: ("yes" if v else "no") if isinstance(v, bool) else v for k, v in entry.items()}
        return {}

    def _label_dimension(self, field: dict, node: str) -> None:
        """Like the table loader: a dimension's group_label is whatever its recipe or lexicanum gives it,
        with no default. A node override's group_label wins."""
        explicit = self._override(node).group_label or self._lex(field["name"]).get("group_label")
        if explicit:
            field["group_label"] = explicit

    def _apply_measure_attrs(self, measure: dict) -> None:
        """Set a measure's recipe attributes (cookbook measure_recipes), then its lexicanum ones, which win.

        value_format and value_format_name exclude each other: one set here replaces the other's default.
        """
        name = measure["name"]
        formats = ("value_format", "value_format_name")

        def layer(attrs: dict) -> None:
            for key in formats:
                if key in attrs:
                    for other in formats:
                        if other != key:
                            measure.pop(other, None)
            measure.update(attrs)

        for recipe in getattr(self.mixer.cookbook, "measure_recipes", None) or []:
            f = recipe.filters
            if f.regex_include and not re.search(f.regex_include, name):
                continue
            if f.regex_exclude and re.search(f.regex_exclude, name):
                continue
            entry = recipe.measure.model_dump(exclude_none=True, mode="json")
            layer({k: ("yes" if v else "no") if isinstance(v, bool) else v for k, v in entry.items()
                   if k in _LEX_MEASURE_KEYS})
        layer({k: v for k, v in self._lex(name).items() if k in _LEX_MEASURE_KEYS})

    def _build_view(self, view: _View) -> None:
        cfg = self.graph.config
        table = self.database_table(view)
        mixture = self.mixer.mixturize(table, config=cfg)
        # Name the view exactly; recipes' prefix/suffix are already in view.name.
        flat = cfg.model_copy(update={"prefix_views": "", "suffix_views": ""})
        from looker_loader.generator.lookml import LookmlGenerator
        looker_views = LookmlGenerator(cli_args=None)._generate_views(mixture, flat)
        if len(looker_views) != 1:
            raise GraphGenerationError(f"view {view.name}: expected one view, got {len(looker_views)}")
        lookml = looker_views[0].model_dump(exclude_none=True, mode="json")
        sql_by_name = self._sql_by_name[view.name]

        # Node of every generated field: base fields by name, recipe variants and measures by the
        # base field name they're built from.
        base_node = {name: col.node for name, (_, col) in sql_by_name.items()}

        def node_of(name: str) -> str:
            if name in base_node:
                return base_node[name]
            for base in sorted(base_node, key=len, reverse=True):
                if name.startswith(f"d_{base}") or name.endswith(f"_{base}"):
                    return base_node[base]
            return view.nodes[0]

        dims = lookml.get("dimensions", [])
        groups = lookml.get("dimension_groups", [])
        measures = lookml.get("measures", [])
        for f in dims + groups:
            f.pop("primary_key", None)

        def group_label(name: str, node: str) -> str:
            return self._override(node).group_label or self._lex(name).get("group_label") or words(node)

        node_fields: Dict[str, List[str]] = {n: [] for n in view.nodes}
        for d in dims:
            node = node_of(d["name"])
            self._label_dimension(d, node)
            self._own_group(d, node, view)
            node_fields[node].append(d["name"])
        for g in groups:
            node = node_of(g["name"])
            self._label_dimension(g, node)
            self._own_group(g, node, view)
            node_fields[node].extend(f"{g['name']}_{tf}" for tf in g.get("timeframes", []))
        for m in measures:
            node = node_of(m["name"])
            m["group_label"] = group_label(m["name"], node)
            self._own_group(m, node, view)
            node_fields[node].append(m["name"])

        # looker_loader.hidden: hide the dimension of such a property.
        for f in dims + groups:
            for name, (sql, col) in sql_by_name.items():
                if f.get("sql") == sql and self._is_hidden(col):
                    f["hidden"] = "yes"

        # (node, property) -> ${view.ref}: a dimension's name, or a dimension group's _raw.
        for d in dims:
            for name, (sql, col) in sql_by_name.items():
                if d.get("sql") == sql:
                    view.refs[(col.node, col.prop)] = d["name"]
        for g in groups:
            for name, (sql, col) in sql_by_name.items():
                if g.get("sql") == sql:
                    if "raw" not in g.get("timeframes", []):
                        g["timeframes"] = ["raw"] + g.get("timeframes", [])
                        node_fields[col.node].insert(0, f"{g['name']}_raw")
                    view.refs[(col.node, col.prop)] = f"{g['name']}_raw"

        # Graph measures: AGG() over the measure column.
        names = self._names(view)
        for col in self._columns_of(view):
            c = col.column
            if not c.is_measure:
                continue
            name = names[(col.node, col.prop)]
            prop = next((p for p in self.metadata.node(col.node).properties if p.name == col.prop), None)
            measure = {
                "name": name,
                "type": "number",
                "group_label": words(col.node),
                "description": c.description or (prop.description if prop else None),
                "value_format_name": _MEASURE_FORMATS.get(c.type.upper()),
                "sql": f"AGG(${{TABLE}}.{c.name})",
            }
            measure["group_label"] = self._override(col.node).group_label or measure["group_label"]
            self._apply_measure_attrs(measure)
            if not cfg.include_descriptions:
                measure.pop("description", None)
            measures.append(measure)
            node_fields[col.node].append(name)
            view.measure_refs[(col.node, col.prop)] = name

        # HLL sketches: a merge measure over the BYTES column. Merging is a union, so rows a join
        # duplicates don't inflate the count.
        for col in self._columns_of(view):
            name = self._sketch_name(col, view)
            if not name:
                continue
            prop = self._property(col.node, col.prop)
            measure = {
                "name": name,
                "type": "number",
                "group_label": self._override(col.node).group_label or words(col.node),
                "description": col.column.description or (prop.description if prop else None),
                "value_format_name": "decimal_0",
                "sql": f"HLL_COUNT.MERGE(${{TABLE}}.{col.column.name})",
            }
            self._apply_measure_attrs(measure)
            if not cfg.include_descriptions:
                measure.pop("description", None)
            measures.append(measure)
            node_fields[col.node].append(name)
            view.measure_refs[(col.node, col.prop)] = name

        if view.start is not None:
            self._add_primary_key(view, dims, node_fields)
            self._add_partition(view, groups)

        lookml["dimensions"] = dims
        lookml["dimension_groups"] = groups
        lookml["measures"] = measures
        lookml["sets"] = [{"name": snake(n), "fields": node_fields[n]} for n in view.nodes if node_fields[n]]
        if view.start is None:
            lookml["extension"] = "required"
        else:
            lookml["sql_table_name"] = self._graph_expand(view.start)
        if view.extends:
            lookml["extends__all"] = [view.extends]
        view.node_fields = node_fields
        view.lookml = lookml

    def _derived_specs(self) -> List[Tuple[str, str, str, List[Tuple[str, str]]]]:
        """[(declaring node, measure name, expression, [(node, property) it references])]"""
        specs, seen = [], {}
        for node in self.metadata.nodeTables:
            for prop in node.properties:
                for raw in prop.extension_values(EXT_DERIVED):
                    where = f"{node.name}.{prop.name}"
                    match = _DERIVED_SPEC.match(raw)
                    if not match:
                        raise GraphGenerationError(f"{where}: {EXT_DERIVED} must be '<name> = <expression>', got {raw!r}")
                    name, expression = match.groups()
                    if name in seen:
                        raise GraphGenerationError(f"derived measure {name} is declared on {seen[name]} and {where}")
                    seen[name] = where
                    refs = [(n, p) for n, p in _DERIVED_REF.findall(expression)]
                    if not refs:
                        raise GraphGenerationError(f"derived measure {name} ({where}) references no {{Node.property}}")
                    for ref_node, ref_prop in refs:
                        if ref_node not in self._node_names:
                            raise GraphGenerationError(f"derived measure {name} ({where}): unknown node {ref_node}")
                        target = self._property(ref_node, ref_prop)
                        if target is None:
                            raise GraphGenerationError(
                                f"derived measure {name} ({where}): {ref_node} has no property {ref_prop}")
                        if not (target.is_measure or target.extension_values(EXT_HLL)):
                            raise GraphGenerationError(
                                f"derived measure {name} ({where}): {ref_node}.{ref_prop} is neither a graph "
                                f"measure nor a sketch, so it can't be used outside an aggregate")
                    specs.append((node.name, name, expression, refs))
        return specs

    def _add_derived_measures(self) -> None:
        """Cross-node measures: one per root view that reaches every node the expression uses"""
        for declaring, name, expression, refs in self._derived_specs():
            placed = False
            for view in self.views.values():
                if view.start is None or not {n for n, _ in refs} <= set(view.all_nodes):
                    continue
                available = dict(view.measure_refs)
                for base in view.extends:
                    available.update(self.views[base].measure_refs)

                def resolve(match: "re.Match") -> str:
                    return "${" + available[(match.group(1), match.group(2))] + "}"

                sql = _DERIVED_REF.sub(resolve, expression)
                node = declaring if declaring in view.nodes else view.start
                measure = {
                    "name": name,
                    "type": "number",
                    "group_label": self._override(node).group_label or words(node),
                    "sql": sql,
                }
                self._apply_measure_attrs(measure)
                view.lookml.setdefault("measures", []).append(measure)
                view.node_fields.setdefault(node, []).append(name)
                for s in view.lookml.get("sets", []):
                    if s["name"] == snake(node):
                        s["fields"].append(name)
                        break
                else:
                    view.lookml.setdefault("sets", []).append({"name": snake(node), "fields": [name]})
                placed = True
            if not placed:
                raise GraphGenerationError(
                    f"derived measure {name} uses {sorted({n for n, _ in refs})}, but no root view reaches all of "
                    f"them. A query follows one join path: reach them from one start node, or drop the measure.")

    def _build_edge_view(self, edge: GraphEdgeTable) -> dict:
        """A plain view over an edge table of its own: hidden dimensions for its key and link columns"""
        lookml = self.edge_views[edge.name]
        dims, seen = [], []
        links = {}
        for side in (edge.sourceNodeReference, edge.destinationNodeReference):
            node = self.metadata.node(side.nodeTable)
            for edge_col, node_col in zip(side.edgeTableColumns, side.nodeTableColumns):
                links.setdefault(edge_col, (side.nodeTable, node, node_col))
        for column in list(edge.keyColumns) + [c for c in links if c not in edge.keyColumns]:
            if column in seen:
                continue
            seen.append(column)
            dim = {"name": column, "hidden": "yes", "sql": f"${{TABLE}}.{column}"}
            if column in links:
                node_name, node, node_col = links[column]
                prop = node.property_for_expression(node_col)
                kind = ((prop.dataType or {}).get("typeKind") if prop else None) or "STRING"
                if kind.upper() in _MEASURE_FORMATS:
                    dim["type"] = "number"
                dim["description"] = f"{node_name}'s {node_col}."
            dims.append(dim)
        if len(edge.keyColumns) == 1:
            next(d for d in dims if d["name"] == edge.keyColumns[0])["primary_key"] = "yes"
        else:
            columns = ", '|', ".join(f"CAST(${{TABLE}}.{c} AS STRING)" for c in edge.keyColumns)
            dims.insert(0, {"name": f"{edge.name.lower()}_key", "primary_key": "yes", "hidden": "yes",
                            "description": f"Key of {edge.name}: {', '.join(edge.keyColumns)}.",
                            "sql": f"CONCAT({columns})"})
        lookml.update({"sql_table_name": f"`{edge.dataSourceTable.fqn}`", "dimensions": dims})
        return lookml

    def _graph_expand(self, start: str) -> str:
        name = f"@{{{self.graph.graph_constant}}}" if self.graph.graph_constant else self.graph.fqn
        return f"GRAPH_EXPAND('{name}', start_node => '{start}')"

    def _add_primary_key(self, view: _View, dims: List[dict], node_fields: Dict[str, List[str]]) -> None:
        node = self.metadata.node(view.start)
        props = [node.property_for_expression(k) for k in node.keyColumns]
        if None in props:
            raise GraphGenerationError(f"{view.start}: key column(s) {node.keyColumns} aren't all properties")
        refs = [view.refs.get((view.start, p.name)) for p in props]
        if len(props) == 1 and refs[0] and not refs[0].endswith("_raw"):
            pk = next(d for d in dims if d["name"] == refs[0])
            pk["primary_key"] = "yes"
            return
        name = f"{snake(view.start)}_key"
        columns = ", '|', ".join(f"CAST(${{TABLE}}.{view.start}_{p.name} AS STRING)" for p in props)
        dims.insert(0, {
            "name": name,
            "primary_key": "yes",
            "hidden": "yes",
            "description": f"Key of {view.start}: {', '.join(p.name for p in props)}.",
            "sql": f"CONCAT({columns})",
        })
        node_fields[view.start].insert(0, name)

    def _add_partition(self, view: _View, groups: List[dict]) -> None:
        node = self.metadata.node(view.start)
        column = self.definition.partition_column(node)
        if column is None:
            return
        prop = node.property_for_expression(column)
        ref = view.refs.get((view.start, prop.name)) if prop else None
        if not ref or not ref.endswith("_raw"):
            raise GraphGenerationError(
                f"{view.start}'s table is partitioned on {column}, but {column} isn't a date property "
                f"of the node, so joins to {view.name} can't get a date guard. Add it to the graph."
            )
        group = next(g for g in groups if f"{g['name']}_raw" == ref)
        col = next(c for c in self._columns[view.start] if c.node == view.start and c.prop == prop.name)
        view.partition = (group["name"], group["timeframes"], col.column.type.upper())

    def _check_names(self) -> None:
        """Field names must be unique within a view, including the views it extends"""
        for view in self.views.values():
            names = []
            for v in [view] + [self.views[b] for b in view.extends]:
                names += [f["name"] for f in v.lookml.get("dimensions", []) + v.lookml.get("measures", [])]
                names += [f"{g['name']}_{tf}" for g in v.lookml.get("dimension_groups", [])
                          for tf in g.get("timeframes", [])]
            dupes = sorted({n for n in names if names.count(n) > 1})
            if dupes:
                raise GraphGenerationError(
                    f"field(s) {dupes} are defined twice in {view.name}: set a field_prefix under nodes:")

    # ---- explores ----------------------------------------------------------------------------

    def _owner(self, edge: GraphEdgeTable) -> Optional[Tuple[GraphNodeReference, GraphNodeReference]]:
        """(the side whose node is stored on the edge's table, the other side)"""
        for side, other in ((edge.sourceNodeReference, edge.destinationNodeReference),
                            (edge.destinationNodeReference, edge.sourceNodeReference)):
            node = self.metadata.node(side.nodeTable)
            if node.dataSourceTable.fqn == edge.dataSourceTable.fqn and side.edgeTableColumns == side.nodeTableColumns:
                return side, other
        return None

    def _followed(self, edge: GraphEdgeTable) -> bool:
        a, b = edge.sourceNodeReference.nodeTable, edge.destinationNodeReference.nodeTable
        return any({a, b} <= {s, *self._reach[s]} for s in self._node_names)

    def _edge_props(self, owner: GraphNodeReference, other: GraphNodeReference) -> Optional[List[Tuple[str, str]]]:
        """[(owner property, other node's property)] for the edge's columns"""
        owner_node = self.metadata.node(owner.nodeTable)
        other_node = self.metadata.node(other.nodeTable)
        pairs = []
        for edge_col, node_col in zip(other.edgeTableColumns, other.nodeTableColumns):
            a = owner_node.property_for_expression(edge_col)
            b = other_node.property_for_expression(node_col)
            if a is None or b is None:
                return None
            pairs.append((a.name, b.name))
        return pairs

    def _foreign_key(self, view: _View, target: str) -> Optional[List[Tuple[str, str]]]:
        """[(node, property)] in the view that reference target's key, in key order"""
        key = self.metadata.node(target).keyColumns
        candidates = []
        for edge in self.metadata.edgeTables:
            sides = self._owner(edge)
            if not sides:
                continue
            owner, other = sides
            if other.nodeTable != target or owner.nodeTable not in view.all_nodes or owner.nodeTable == target:
                continue
            if sorted(other.nodeTableColumns) != sorted(key):
                continue
            pairs = self._edge_props(owner, other)
            if pairs is None:
                continue
            by_key = dict(zip(other.nodeTableColumns, pairs))
            candidates.append((owner.nodeTable != view.start, [(owner.nodeTable, by_key[k][0]) for k in key]))
        return sorted(candidates, key=lambda c: c[0])[0][1] if candidates else None

    def _ref(self, view: _View, node: str, prop: str) -> Optional[str]:
        for v in [view] + [self.views[b] for b in view.extends]:
            if (node, prop) in v.refs:
                return v.refs[(node, prop)]
        return None

    def _join_on(self, x: _View, v: _View) -> Optional[List[Tuple[str, str]]]:
        """[(field in x, field in v)] joining v straight to x (rule a, else b), or None"""
        return self._join_on_edge(x, v) or self._join_on_shared(x, v)

    def _join_on_edge(self, x: _View, v: _View) -> Optional[List[Tuple[str, str]]]:
        """a) an edge GRAPH_EXPAND doesn't follow, stored on a node's table"""
        for edge in self.metadata.edgeTables:
            if self._followed(edge):
                continue
            sides = self._owner(edge)
            if not sides:
                continue
            owner, other = sides
            pairs = self._edge_props(owner, other)
            if pairs is None:
                continue
            for left, right, flip in ((x, v, False), (v, x, True)):
                if owner.nodeTable in left.all_nodes and other.nodeTable in right.all_nodes:
                    refs = [(self._ref(left, owner.nodeTable, a), self._ref(right, other.nodeTable, b)) for a, b in pairs]
                    if all(l and r for l, r in refs):
                        return [(r, l) for l, r in refs] if flip else refs
        return None

    def _join_on_shared(self, x: _View, v: _View) -> Optional[List[Tuple[str, str]]]:
        """b) a node both reach"""
        for node in self._node_names:
            if node in (x.start, v.start) or node not in x.all_nodes or node not in v.all_nodes:
                continue
            fx, fv = self._foreign_key(x, node), self._foreign_key(v, node)
            if fx and fv:
                refs = [(self._ref(x, *a), self._ref(v, *b)) for a, b in zip(fx, fv)]
                if all(l and r for l, r in refs):
                    return refs
        return None

    def _side_refs(self, view: _View, side: GraphNodeReference) -> Optional[List[Tuple[str, str]]]:
        """[(field in view, edge table column)] for one end of an edge, or None"""
        if side.nodeTable not in view.all_nodes:
            return None
        node = self.metadata.node(side.nodeTable)
        pairs = []
        for edge_col, node_col in zip(side.edgeTableColumns, side.nodeTableColumns):
            prop = node.property_for_expression(node_col)
            ref = self._ref(view, side.nodeTable, prop.name) if prop else None
            if not ref:
                return None
            pairs.append((ref, edge_col))
        return pairs

    def _join_through(self, x: _View, v: _View):
        """c) an edge table of its own between x and v: (edge, [(x field, edge column)],
        [(edge column, v field)], v's end of the edge), or None"""
        for edge in self._own_edges:
            for near, far in ((edge.sourceNodeReference, edge.destinationNodeReference),
                              (edge.destinationNodeReference, edge.sourceNodeReference)):
                left, right = self._side_refs(x, near), self._side_refs(v, far)
                if left and right:
                    return edge, left, [(c, f) for f, c in right], far
        return None

    def _date_bound(self, view: _View, days: int) -> str:
        _, _, bq_type = view.partition
        tz = f"'{self.graph.timezone}'" if self.graph.timezone else ""
        bound = f"DATE_SUB(CURRENT_DATE({tz}), INTERVAL {days} DAY)"
        if bq_type == "TIMESTAMP":
            return f"TIMESTAMP({bound}{', ' + tz if tz else ''})"
        if bq_type == "DATETIME":
            return f"DATETIME({bound})"
        return bound

    def _guard(self, view: _View) -> str:
        group, timeframes, _ = view.partition
        days = self._override(view.start).window_days or self.graph.default_window_days
        filtered = " or ".join(f"{view.name}.{group}_{tf}._is_filtered" for tf in timeframes)
        indent = "\n      "
        return (
            f"{indent}{{% unless {filtered} %}}"
            f"{indent}AND ${{{view.name}.{group}_raw}} >= {self._date_bound(view, days)}"
            f"{indent}{{% endunless %}}"
        )

    def _own_group(self, field: dict, node: str, view: "_View") -> None:
        """Put a reached node's field under its own heading in the explore's field picker

        GRAPH_EXPAND flattens the nodes a start node reaches into one table, so they share one view. A
        field-level view_label makes each node its own top-level group, as if it had its own view.
        """
        if node != view.start and view.start is not None:
            field["view_label"] = self._override(node).view_label or words(node)

    def _view_label(self, view: _View) -> str:
        return self._override(view.start).view_label or words(view.start)

    def _explore(self, explore: GraphExplore) -> Tuple[dict, List[str]]:
        root_name = self._view_name(explore.root)
        if explore.root not in self.roots:
            raise GraphGenerationError(
                f"explore {explore.name}: {explore.root} isn't a root node. Roots: {self.roots}")
        root = self.views[root_name]
        wanted = explore.joins if explore.joins is not None else [r for r in self.roots if r != explore.root]
        bad = [n for n in wanted if n not in self.roots or n == explore.root]
        if bad:
            raise GraphGenerationError(f"explore {explore.name}: joins {bad} aren't other root nodes. Roots: {self.roots}")

        joined = [root]
        provided = set(root.all_nodes)
        pending = [self.views[self._view_name(n)] for n in wanted]
        joins = []
        edge_views: List[str] = []
        progress = True
        while pending and progress:
            progress = False
            for v in list(pending):
                for x in joined:
                    # a) and c) are edges between the two; b) only a node both reach.
                    on, left = self._join_on_edge(x, v), x.name
                    through = None if on else self._join_through(x, v)
                    if through:
                        edge, x_pairs, on, _ = through
                        left = self.edge_views[edge.name]["name"]
                        if left not in edge_views:
                            joins.append({
                                "name": left,
                                "view_label": words(v.start),
                                "type": "left_outer",
                                "relationship": "one_to_many",
                                "sql_on": " AND ".join(f"${{{x.name}.{a}}} = ${{{left}.{b}}}" for a, b in x_pairs),
                            })
                            edge_views.append(left)
                    elif not on:
                        on = self._join_on_shared(x, v)
                    if on is None:
                        continue
                    sql_on = " AND ".join(f"${{{left}.{a}}} = ${{{v.name}.{b}}}" for a, b in on)
                    if v.partition:
                        sql_on += self._guard(v)
                    v_key = self.metadata.node(v.start).keyColumns
                    v_props = {self.metadata.node(v.start).property_for_expression(k).name for k in v_key}
                    many_to_one = {b for _, b in on} == {self._ref(v, v.start, p) for p in v_props}
                    new_nodes = [n for n in v.all_nodes if n not in provided]
                    join = {
                        "name": v.name,
                        "view_label": self._view_label(v),
                        "type": "left_outer",
                        "relationship": "many_to_one" if many_to_one else "one_to_many",
                        "sql_on": sql_on,
                    }
                    if len(new_nodes) < len(v.all_nodes):
                        join["fields"] = [f"{v.name}.{snake(n)}*" for n in new_nodes
                                          if self._has_set(v, n)]
                    joins.append(join)
                    provided.update(v.all_nodes)
                    joined.append(v)
                    pending.remove(v)
                    progress = True
                    break
        for v in pending:
            message = f"explore {explore.name}: nothing in the graph connects {v.start} to it"
            if explore.joins is not None:
                raise GraphGenerationError(message)
            logging.warning("%s, skipping it", message)

        result = {
            "name": explore.name,
            "label": explore.label,
            "description": explore.description,
            "hidden": "yes" if explore.hidden else None,
            "view_label": self._view_label(root),
            "joins": joins,
        }
        if explore.name != root.name:
            result["view_name"] = root.name
        if root.partition:
            group, timeframes, _ = root.partition
            tf = "date" if "date" in timeframes else next(t for t in timeframes if t != "raw")
            days = self._override(root.start).window_days or self.graph.default_window_days
            result["always_filter"] = {"filters__all": [[{f"{root.name}.{group}_{tf}": f"{days} days"}]]}
        names = [v.name for v in joined] + edge_views
        return result, names

    def _has_set(self, view: _View, node: str) -> bool:
        for v in [view] + [self.views[b] for b in view.extends]:
            if any(s["name"] == snake(node) for s in v.lookml.get("sets", [])):
                return True
        return False

    # ---- output ------------------------------------------------------------------------------

    def _include(self, view_name: str) -> str:
        return f"/{self.graph.views_path.strip('/')}/{view_name}.view.lkml"

    @staticmethod
    def _dump(document: dict) -> str:
        return fix_multiline_indentation(lkml.dump(_ordered(remove_empty_from_dict(document))))

    @property
    def header(self) -> str:
        """First line of every generated file, used to find stale ones"""
        return f"# Generated by looker_loader from the property graph {self.graph.fqn}. Don't edit: regenerate."

    def _direct_joins(self, root: str) -> int:
        """How many other root views join straight to root's view"""
        base = self.views[self._view_name(root)]
        return sum(self._join_on(base, self.views[self._view_name(r)]) is not None
                   for r in self.roots if r != root)

    def auto_explores(self) -> List[GraphExplore]:
        """With no explores configured: one explore for the whole graph, named after it.

        Its base is the root view the most other root views join straight to. Ties go to a view
        over an unpartitioned table (no always_filter), then to the first in the graph's order.
        """
        if not self.roots:
            return []
        root = max(self.roots, key=lambda r: (self._direct_joins(r),
                                              self.views[self._view_name(r)].partition is None,
                                              -self.roots.index(r)))
        logging.info("Graph %s: one explore, based on %s", self.graph.graph_id, root)
        label = words(self.graph.graph_id).replace("_", " ").title()
        return [GraphExplore(name=snake(self.graph.graph_id), root=root, label=label)]

    def remove_stale_files(self, output_dir: str, keep) -> List[str]:
        """Delete this graph's generated files that the graph no longer produces (e.g. a renamed node)"""
        root = pathlib.Path(output_dir)
        removed = []
        for folder in {self.graph.views_path.strip("/"), self.graph.explores_path.strip("/")}:
            for path in sorted((root / folder).glob("*.lkml")):
                relative = f"{folder}/{path.name}"
                if relative in keep:
                    continue
                with path.open() as f:
                    first = f.readline().rstrip("\n")
                if first == self.header:
                    path.unlink()
                    removed.append(relative)
        return removed

    def generate(self) -> Dict[str, str]:
        """{path relative to the LookML project root: file contents}"""
        self.plan()
        for view in self.views.values():
            if view.start is None:
                self._build_view(view)
        for view in self.views.values():
            if view.start is not None:
                self._build_view(view)
        self._add_derived_measures()
        self._check_names()
        for edge in self._own_edges:
            self._build_edge_view(edge)

        files = {}
        header = f"{self.header}\n"
        for view in self.views.values():
            document = {"views": [view.lookml]}
            if view.extends:
                document = {"includes": [self._include(b) for b in view.extends], **document}
            path = f"{self.graph.views_path.strip('/')}/{view.name}.view.lkml"
            files[path] = header + self._dump(document)
        for lookml in self.edge_views.values():
            path = f"{self.graph.views_path.strip('/')}/{lookml['name']}.view.lkml"
            files[path] = header + self._dump({"views": [lookml]})

        configured = self.graph.explores or self.auto_explores()
        if configured:
            explores, includes = [], []
            for explore in configured:
                result, names = self._explore(explore)
                explores.append(result)
                includes.extend(self._include(n) for n in names if self._include(n) not in includes)
            path = f"{self.graph.explores_path.strip('/')}/{self.graph.graph_id}.explore.lkml"
            files[path] = header + self._dump({"includes": includes, "explores": explores})
        return files
