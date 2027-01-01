"""Провайдерские адаптеры и HTTP keep-alive пул для ModelRouter."""

from vazir.agent.providers.discovery import discover_cloud_models, merge_discovered_models
from vazir.agent.providers.http_pool import KeepAliveStream, open_keepalive_stream

__all__ = [
    "KeepAliveStream",
    "discover_cloud_models",
    "merge_discovered_models",
    "open_keepalive_stream",
]
