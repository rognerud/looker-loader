"""Models for a BigQuery property graph's definition.

Three sources make up a graph's definition:
- INFORMATION_SCHEMA.PROPERTY_GRAPHS.property_graph_metadata_json: node and edge tables, keys,
  properties (with measures) and how each edge references its nodes;
- BQ.SHOW_GRAPH_EXPAND_SCHEMA per start node: the exact columns of GRAPH_EXPAND from that node;
- the node tables' metadata (tables.get): partitioning.

Both graph sources are BigQuery preview features, so unknown keys are allowed and kept.
"""

import json
from typing import Dict, List, Optional, Tuple

from pydantic import BaseModel, ConfigDict, Field, field_validator


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="allow")


class GraphTableReference(_Lenient):
    projectId: str
    datasetId: str
    tableId: str

    @property
    def fqn(self) -> str:
        return f"{self.projectId}.{self.datasetId}.{self.tableId}"


class GraphProperty(_Lenient):
    name: str
    expression: Optional[str] = None
    expressionKind: Optional[str] = None
    dataType: Optional[dict] = None
    info: Optional[dict] = None

    @property
    def is_measure(self) -> bool:
        return self.expressionKind == "MEASURE"

    @property
    def description(self) -> Optional[str]:
        return (self.info or {}).get("description")

    @property
    def extensions(self) -> List[Tuple[str, str]]:
        """The property's OPTIONS(extensions=[(key, value), ...]) as (key, value) pairs, in order.

        BigQuery's JSON shape for extensions isn't confirmed (preview feature), so this is the only
        place that reads it: from `info.extensions` or a top-level `extensions`, as a list of
        [key, value] pairs, of {"key", "value"} objects (also `_field_1`/`_field_2`, `k`/`v`),
        or as one {key: value} object. Keys can repeat.
        """
        raw = (self.info or {}).get("extensions", self.model_extra.get("extensions") if self.model_extra else None)
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                return []
        if isinstance(raw, dict):
            raw = list(raw.items())
        pairs: List[Tuple[str, str]] = []
        for item in raw or []:
            if isinstance(item, dict):
                for kk, vk in (("key", "value"), ("_field_1", "_field_2"), ("k", "v")):
                    if kk in item and vk in item:
                        item = (item[kk], item[vk])
                        break
                else:
                    continue
            if isinstance(item, (list, tuple)) and len(item) == 2:
                pairs.append((str(item[0]), str(item[1])))
        return pairs

    def extension_values(self, key: str) -> List[str]:
        """Every value set for an extension key"""
        return [v for k, v in self.extensions if k == key]


class GraphLabel(_Lenient):
    label: str
    properties: List[GraphProperty] = Field(default_factory=list)
    info: Optional[dict] = None


class GraphNodeReference(_Lenient):
    nodeTable: str
    edgeTableColumns: List[str]
    nodeTableColumns: List[str]


class GraphNodeTable(_Lenient):
    name: str
    dataSourceTable: GraphTableReference
    keyColumns: List[str]
    labelAndProperties: List[GraphLabel] = Field(default_factory=list)

    @property
    def properties(self) -> List[GraphProperty]:
        """All properties over all labels, first definition wins"""
        seen: Dict[str, GraphProperty] = {}
        for label in self.labelAndProperties:
            for prop in label.properties:
                seen.setdefault(prop.name, prop)
        return list(seen.values())

    def property_for_expression(self, column: str) -> Optional[GraphProperty]:
        """The non-measure property that exposes a table column as-is"""
        for prop in self.properties:
            if not prop.is_measure and prop.expression == column:
                return prop
        return None

    @property
    def description(self) -> Optional[str]:
        for label in self.labelAndProperties:
            if label.info and label.info.get("description"):
                return label.info["description"]
        return None


class GraphEdgeTable(GraphNodeTable):
    sourceNodeReference: GraphNodeReference
    destinationNodeReference: GraphNodeReference


class GraphMetadata(_Lenient):
    nodeTables: List[GraphNodeTable]
    edgeTables: List[GraphEdgeTable] = Field(default_factory=list)

    def node(self, name: str) -> GraphNodeTable:
        for node in self.nodeTables:
            if node.name == name:
                return node
        raise KeyError(f"graph has no node table {name}")


class ExpandColumn(_Lenient):
    """One column of GRAPH_EXPAND's output: <Node>_<property>"""
    name: str
    type: str
    mode: Optional[str] = None
    description: Optional[str] = None
    is_measure: bool = False

    @field_validator("description", mode="before")
    @classmethod
    def unwrap_description(cls, value):
        """SHOW_GRAPH_EXPAND_SCHEMA returns descriptions as JSON: {"description": "..."}"""
        if isinstance(value, str) and value.startswith("{"):
            try:
                return json.loads(value).get("description")
            except (ValueError, AttributeError):
                return value
        return value


class GraphDefinition(BaseModel):
    """Everything the generator needs about one graph, fetched or loaded from fixtures"""
    metadata: GraphMetadata
    expand: Dict[str, List[ExpandColumn]] = Field(
        ..., description="GRAPH_EXPAND columns, keyed by start node name"
    )
    tables: Dict[str, dict] = Field(
        default_factory=dict, description="tables.get JSON, keyed by project.dataset.table"
    )

    def partition_column(self, node: GraphNodeTable) -> Optional[str]:
        """The node table's time-partitioning column, if any"""
        table = self.tables.get(node.dataSourceTable.fqn) or {}
        return (table.get("timePartitioning") or {}).get("field")
