"""CentralBrain client-side code indexer (Phase 12.2).

Runs on the developer's PC, never in the server image. Produces a ``centralbrain.code-graph/1`` payload that holds
structure only: names, kinds, paths, line numbers and edges. Code bodies, string literals and config values never
leave the machine. See docs/code-graph.md.
"""

__version__ = "1.0.0"
PAYLOAD_FORMAT = "centralbrain.code-graph/1"
GRAPHIFY_PIN = "0.9.118"
