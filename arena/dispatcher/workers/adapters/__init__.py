"""Worker driver 适配器。"""

from arena.dispatcher.workers.adapters.agent_cli import AgentCliDriver
from arena.dispatcher.workers.adapters.mock import MockDriver

__all__ = ["AgentCliDriver", "MockDriver"]
