"""Drive the table (non-graph) path of the CLI against a fake BigQuery, and collect what it writes.

Nothing here knows about graphs, so the same helper runs against code from before the graph
feature existed. That is how the golden files in fixtures/table_run were made.
"""

import copy
import pathlib
import shutil
import sys

import yaml

FIXTURES = pathlib.Path(__file__).parent

_DS = {"projectId": "proj", "datasetId": "ds"}

SCHEMAS = {
    "orders": {
        "tableReference": {**_DS, "tableId": "orders"},
        "schema": {"fields": [
            {"name": "pk_order", "type": "STRING", "description": "pk of the order"},
            {"name": "customer_id", "type": "STRING"},
            {"name": "watch_seconds", "type": "INTEGER", "description": "time watched"},
            {"name": "created", "type": "DATE"},
            {"name": "items", "type": "RECORD", "mode": "REPEATED", "fields": [
                {"name": "item_id", "type": "STRING"},
                {"name": "price", "type": "FLOAT"},
            ]},
        ]},
    },
    "users": {
        "tableReference": {**_DS, "tableId": "users"},
        "schema": {"fields": [
            {"name": "pk_user", "type": "STRING"},
            {"name": "country_code", "type": "STRING"},
            {"name": "signup_ts", "type": "TIMESTAMP"},
        ]},
        "clustering": {"fields": ["country_code"]},
    },
}


def run_tables(tmp_path: pathlib.Path, monkeypatch, *, lex=False, graphs=None, argv=()) -> dict:
    """Run the CLI over the fake dataset in tmp_path. Returns {relative path: contents} of the output."""
    from looker_loader import cli as cli_module
    from looker_loader.databases.bigquery.database import BigQueryDatabase

    config = {"loader": {"output_path": "out", "lexicanum": lex},
              "bigquery": [{"project_id": "proj", "dataset_id": "ds", "config": {"prefix_views": "t_"}}]}
    if graphs is not None:
        config["graphs"] = graphs
    (tmp_path / "loader_config.yml").write_text(yaml.safe_dump({"config": config}))
    shutil.copy(FIXTURES / "basic" / "loader_recipe.yml", tmp_path / "loader_recipe.yml")

    async def fetch_schema(self, project_id, dataset_id, table_id, config=None):
        return copy.deepcopy(SCHEMAS[table_id]), config  # the parser edits it in place

    monkeypatch.setattr(BigQueryDatabase, "init", lambda self, impersonate=None: setattr(self, "credentials", object()))
    monkeypatch.setattr(BigQueryDatabase, "get_tables_in_dataset", lambda self, project, dataset: list(SCHEMAS))
    monkeypatch.setattr(BigQueryDatabase, "_async_fetch_table_schema", fetch_schema)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["looker_loader", "--config", ".", *argv])

    cli_module.Cli().run()

    out = tmp_path / "out"
    return {str(p.relative_to(out)): p.read_text() for p in sorted(out.rglob("*")) if p.is_file()}


def lexicanum(tmp_path: pathlib.Path) -> dict:
    """The lexicanum.yml a --lex run wrote."""
    return yaml.safe_load((tmp_path / "lexicanum.yml").read_text())
