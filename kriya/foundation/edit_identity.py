"""The edit contract's identity predicate: when a SEARCH/REPLACE pair, or a whole response's edits, provably change nothing.

ARCH-IMPORT-REGRESSION-1ECBE4A-001: one owner, in the lowest layer, so the Developer agent (``kriya.agents``) and the edit engine
(``kriya.workflow.file_integrity``) / attribution (``kriya.workflow.attribution``) ask the SAME question without the agents package
importing ``kriya.workflow`` (1ecbe4a's function-local ``agents -> workflow.attribution`` import grew the import cycle and broke the
agents->workflow ratchet). Pure functions of strings: no I/O, no imports outside the standard library.
"""
from __future__ import annotations

from typing import Dict, List, Optional


def block_lines(block: str) -> List[str]:
    """A SEARCH/REPLACE payload as lines; one trailing newline ends the last
    line rather than adding an empty one."""
    if block.endswith("\n"):
        block = block[:-1]
    return block.split("\n")


def edit_changes_nothing(search: str, replace: str) -> bool:
    """True when a SEARCH/REPLACE pair is provably inert: REPLACE is the same
    payload as SEARCH under the edit contract's only line equivalences - CRLF
    reads as LF (the response protocol strips ``\\r`` from every payload line)
    and one trailing newline ends the last line (``block_lines``). Every other
    difference, including a blank line or indentation only, is a change: the
    engine splices REPLACE's lines as given (RUN5-EDIT-IDENTITY-001)."""
    return block_lines(search.replace("\r\n", "\n")) == block_lines(replace.replace("\r\n", "\n"))


def whole_response_changes_nothing(edits: Optional[List[Dict[str, str]]]) -> bool:
    """True when EVERY edit of a response is inert (and there is at least one); see
    ``kriya.workflow.attribution.find_whole_response_no_op`` for why the scope is the whole response, never one edit."""
    if not edits:
        return False
    return all(edit_changes_nothing(e.get("search") or "", e.get("replace") or "") for e in edits)
