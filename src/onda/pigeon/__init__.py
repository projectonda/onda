"""The Piccione: a question from one person to another, between paired nodes (v0.3).

Design record: docs/v0.3-pigeon.md. No model takes part: nothing here imports
the LLM, the memory or the projects, and nothing there reads `pigeon.sqlite`
(tests/test_pigeon.py checks both).
"""

from .service import PigeonError, PigeonService

__all__ = ["PigeonError", "PigeonService"]
