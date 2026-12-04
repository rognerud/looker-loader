from typing import Dict, List, Optional, Union
from pydantic import BaseModel, Field, model_validator, field_validator, ValidationError

class DatasetConfig(BaseModel):
    """Dataset configuration model for Looker Loader"""
    prefix_views: Optional[str] = Field(
        default="",
        description="Prefix to be added to all table names in the dataset"
    )
    suffix_views: Optional[str] = Field(
        default="",
        description="Suffix to be added to all table names in the dataset"
    )
    prefix_files: Optional[str] = Field(
        default="",
        description="Prefix to be added to all file names in the dataset"
    )
    suffix_files: Optional[str] = Field(
        default="",
        description="Suffix to be added to all file names in the dataset"
    )
    regex_include: Optional[str] = Field(
        default=None,
        description="Regex pattern to match table names for loading"
    )
    regex_exclude: Optional[str] = Field(
        default=None,
        description="Regex pattern to exclude table names from loading"
    )
    explore: Optional[bool] = Field(
        default=True,
        description="Whether to create an explore for the dataset"
    )
    unstyled: Optional[bool] = Field(
        default=False,
        description="Whether to create unstyled views for the dataset"
    )
    apply_recipe: Optional[List[str]] = Field(
        default=[],
        description="List of recipe names to apply to the dataset"
    )
    exclude_recipe: Optional[List[str]] = Field(
        default=[],
        description="List of recipe names to exclude from the dataset"
    )
    explores_as_extensions: Optional[bool] = Field(
        default=False,
        description="Whether to create explores as extensions"
    )
    include_descriptions: Optional[bool] = Field(
        default=True,
        description="Whether to create descriptions for views and fields"
    )
    field_types: Optional[List[str]] = Field(
        default=None,
        description="List of field types to include"
    )

class LoaderConfig(BaseModel):
    """Loader configuration model for Looker Loader"""
    lexicanum: Optional[bool] = Field(
        default=False,
        description="Whether to use lexicanum for loading Looker data"
    )
    output_path: Optional[str] = Field(
        default="./output",
        description="Path where the Looker data will be output"
    )
    impersonate_service_account: Optional[Union[str, bool]] = Field(
        default=None,
        description="Service account to impersonate for BigQuery operations"
    )

class BigQuery(BaseModel):
    """BigQuery model for Looker Loader"""
    project_id: str
    dataset_id: str
    config: DatasetConfig = Field(default_factory=DatasetConfig, description="Dataset Configuration")
    tables: Optional[List[str]] = Field(default=None, description="List of tables to load")

class GraphNodeOverride(BaseModel):
    """Per-node settings for a property graph, keyed by the node table's name (e.g. PlayViewing)"""
    view_name: Optional[str] = Field(
        default=None,
        description="Name of the view for this start node. Default: prefix_views + snake_case name"
    )
    view_label: Optional[str] = Field(
        default=None,
        description="view_label of this view in explores"
    )
    field_prefix: Optional[str] = Field(
        default=None,
        description="Prefix for this node's field names. Default: none for the view's start node, "
                    "snake_case node name for nodes reached through the expansion"
    )
    group_label: Optional[str] = Field(
        default=None,
        description="group_label of this node's fields. Default: the node name in words"
    )
    window_days: Optional[int] = Field(
        default=None,
        description="Default date window (days) on joins to this node's view, if its table is partitioned"
    )


class GraphExplore(BaseModel):
    """An explore over a property graph, starting from one start node's view"""
    name: str
    root: str = Field(..., description="Node table name of the explore's base view (e.g. SagaInstance)")
    label: Optional[str] = None
    description: Optional[str] = None
    hidden: Optional[bool] = None
    joins: Optional[List[str]] = Field(
        default=None,
        description="Node names of the views to join. Default: every view the graph connects to the root"
    )


class Graph(BaseModel):
    """A BigQuery property graph to load"""
    project_id: str
    dataset_id: str
    graph_id: str
    location: Optional[str] = Field(
        default=None,
        description="BigQuery location of the graph's dataset (e.g. EU). Default: looked up from the dataset"
    )
    billing_project_id: Optional[str] = Field(
        default=None,
        description="Project that runs the metadata queries. Default: project_id"
    )
    graph_constant: Optional[str] = Field(
        default=None,
        description="Name of a LookML constant holding the graph name. Views then use "
                    "GRAPH_EXPAND('@{constant}', ...) instead of the literal name"
    )
    default_window_days: int = Field(
        default=7,
        description="Default date window (days) on joins to views over partitioned tables"
    )
    timezone: Optional[str] = Field(
        default=None,
        description="Time zone of CURRENT_DATE() in the default date windows (e.g. Europe/Oslo). Default: UTC"
    )
    views_path: str = Field(
        default="views",
        description="Directory for view files, relative to output_path (the LookML project root)"
    )
    explores_path: str = Field(
        default="explores",
        description="Directory for the explore file, relative to output_path"
    )
    config: DatasetConfig = Field(default_factory=DatasetConfig, description="Recipe and naming settings")
    explores: List[GraphExplore] = Field(
        default_factory=list,
        description="Explores to generate. Default: one explore for the whole graph, named after it, "
                    "based on the root node the most other root nodes join straight to"
    )
    nodes: Dict[str, GraphNodeOverride] = Field(default_factory=dict)

    @property
    def fqn(self) -> str:
        """project.dataset.graph"""
        return f"{self.project_id}.{self.dataset_id}.{self.graph_id}"


class Config(BaseModel):
    """Config model for Looker Loader"""
    bigquery: List[BigQuery] = Field(default_factory=list)
    graphs: List[Graph] = Field(default_factory=list)
    loader: Optional[LoaderConfig] = Field(
        default_factory=LoaderConfig,
    )
