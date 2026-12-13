"""agents_tiktok — provenance-first research corpus for agent-accessible TikTok search.

Design constraints (see docs/DECISIONS.md):
  * No live TikTok access is claimed anywhere in this package. Collectors are
    adapters that must be supplied with a transport; the only bundled transport
    is a local fixture one used by tests.
  * Every stored observation keeps its raw payload and a source URL, so any
    derived claim can be traced back to evidence.
  * Writes are transactional: a collection run either commits entirely or not
    at all, and duplicates are resolved by deterministic content keys.
"""

__version__ = "0.1.0"
