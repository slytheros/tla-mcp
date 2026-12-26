"""Wire the approved workspace to its local adapters."""

from collections.abc import Callable

from tla_mcp.adapters.sany import SanyAdapter
from tla_mcp.adapters.sqlite_store import SQLiteStore
from tla_mcp.config import validate_config
from tla_mcp.domain import WorkspaceConfig
from tla_mcp.index import SemanticIndex
from tla_mcp.service import WorkspaceOperations
from tla_mcp.verification import JobSupervisor


class WorkspaceService(WorkspaceOperations):
    def __init__(self, config: WorkspaceConfig, *, config_loader: Callable[[], WorkspaceConfig] | None = None):
        config = validate_config(config)
        store = SQLiteStore(config)
        index = SemanticIndex(SanyAdapter(config), store)
        super().__init__(config, store, index, lambda: JobSupervisor(config, queries=store),
                         config_loader=config_loader)
