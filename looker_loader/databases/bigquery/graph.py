"""Fetch a BigQuery property graph's definition.

Costs: one INFORMATION_SCHEMA query (billed at the 10 MB minimum), one
BQ.SHOW_GRAPH_EXPAND_SCHEMA call per node table (reads no data) and one tables.get per input
table (free).
"""

import json
import logging

from google.cloud import bigquery

from looker_loader.models.config import Graph
from looker_loader.models.graph import ExpandColumn, GraphDefinition, GraphMetadata

_TABLE_KEYS = ("tableReference", "timePartitioning", "rangePartitioning", "requirePartitionFilter", "clustering")


class GraphNotFoundError(Exception):
    """The property graph doesn't exist, or the credentials can't see it"""


def _client(graph: Graph, credentials) -> bigquery.Client:
    return bigquery.Client(
        credentials=credentials,
        project=graph.billing_project_id or graph.project_id,
        location=graph.location,
    )


def fetch_metadata(client: bigquery.Client, graph: Graph) -> dict:
    """property_graph_metadata_json of the graph"""
    sql = (
        "SELECT TO_JSON_STRING(property_graph_metadata_json) AS metadata "
        f"FROM `{graph.project_id}.{graph.dataset_id}.INFORMATION_SCHEMA.PROPERTY_GRAPHS` "
        "WHERE property_graph_name = @graph_id"
    )
    job_config = bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("graph_id", "STRING", graph.graph_id)]
    )
    rows = list(client.query(sql, job_config=job_config).result())
    if not rows:
        raise GraphNotFoundError(f"property graph {graph.fqn} not found")
    return json.loads(rows[0]["metadata"])


def fetch_expand_schema(client: bigquery.Client, graph: Graph, start_node: str) -> dict:
    """The output schema of GRAPH_EXPAND from one start node: {"fields": [...]}"""
    script = (
        "DECLARE s STRING; "
        "CALL BQ.SHOW_GRAPH_EXPAND_SCHEMA(@graph, @start_node, s); "
        "SELECT s;"
    )
    job_config = bigquery.QueryJobConfig(
        query_parameters=[
            bigquery.ScalarQueryParameter("graph", "STRING", graph.fqn),
            bigquery.ScalarQueryParameter("start_node", "STRING", start_node),
        ]
    )
    rows = list(client.query(script, job_config=job_config).result())
    return json.loads(rows[0][0])


def fetch_table(client: bigquery.Client, fqn: str) -> dict:
    """The parts of tables.get the generator uses (partitioning)"""
    api = client.get_table(fqn).to_api_repr()
    return {k: api[k] for k in _TABLE_KEYS if k in api}


def fetch_graph(graph: Graph, credentials) -> GraphDefinition:
    """Fetch the graph's metadata, every node's expand schema and the input tables' partitioning"""
    if not graph.location:
        lookup = bigquery.Client(credentials=credentials, project=graph.billing_project_id or graph.project_id)
        location = lookup.get_dataset(f"{graph.project_id}.{graph.dataset_id}").location
        graph = graph.model_copy(update={"location": location})
    client = _client(graph, credentials)
    logging.info("Fetching property graph %s", graph.fqn)
    metadata = GraphMetadata(**fetch_metadata(client, graph))

    expand = {}
    for node in metadata.nodeTables:
        logging.info("Fetching GRAPH_EXPAND schema of %s", node.name)
        schema = fetch_expand_schema(client, graph, node.name)
        expand[node.name] = [ExpandColumn(**f) for f in schema.get("fields", [])]

    tables = {}
    for table in metadata.nodeTables + metadata.edgeTables:
        fqn = table.dataSourceTable.fqn
        if fqn not in tables:
            tables[fqn] = fetch_table(client, fqn)

    return GraphDefinition(metadata=metadata, expand=expand, tables=tables)
