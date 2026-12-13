"""agents_tiktok — provenance-first research corpus for agent-accessible TikTok search.

Design constraints (see docs/DECISIONS.md):
  * Fixture-backed collection stays offline and deterministic; an optional
    Tokscrape browser adapter performs explicitly bounded public reads.
  * Every stored observation keeps a source URL and raw payload, so findings
    can be traced back to evidence.
  * Writes are transactional, and partial collection errors remain visible.
"""

__version__ = "0.1.0"
