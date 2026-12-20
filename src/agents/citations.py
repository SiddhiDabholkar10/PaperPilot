"""
arXiv citations in answer text: one definition for the synthesizer and the agent eval (plan 4.2).

A citation is an arXiv ID inside square brackets, one or several per bracket: "[2404.10636]",
"[2404.10636, 2305.03210]", "[2404.10636; 2305.03210]". A version suffix ("v2") is dropped.
IDs outside brackets are not citations.
"""
import re

_BRACKETS = re.compile(r"\[([^\[\]]*)\]")
_ARXIV_ID = re.compile(r"(?<![\d.])(\d{4}\.\d{4,5})(?:v\d+)?(?!\d)")
# What joins the items of a group: a comma, a semicolon, an ampersand, or the word "and" or "or"
_SEPARATORS = re.compile(r"\s*(?:[,;&]|\band\b|\bor\b)\s*")
# What a removed ID can leave at either end of its item ("A/X" without X leaves "A/")
_DANGLING = " ,;&/-–—"


def cited_ids(text: str) -> list[str]:
    """Every arXiv ID cited in `text`, sorted, each once."""
    return sorted({i for group in _BRACKETS.findall(text or "") for i in _ARXIV_ID.findall(group)})


def remove_ids(text: str, ids) -> str:
    """
    `text` with each of `ids` removed from every bracket it is cited in, one ID at a time: no
    other ID is ever removed, so cited_ids(result) == cited_ids(text) minus `ids`. Within a group
    only the removed IDs go: "[A, B, C]", "[A, B and C]" and "[A, B or C]" without C are "[A, B]"; the items
    left are joined by ", ". A bracket left with no ID is removed whole (with any text beside the
    IDs, e.g. "[C, Table 2]"). A bracket citing none of `ids` is left exactly as it was.
    Whitespace outside brackets is not tidied here.
    """
    drop = set(ids)

    def drop_ids(item: str) -> str:
        # Each removed ID on its own; an item that also cites a kept ID keeps that ID
        return _ARXIV_ID.sub(lambda m: "" if m.group(1) in drop else m.group(0), item).strip(_DANGLING)

    def fix(match: re.Match) -> str:
        if not drop & set(_ARXIV_ID.findall(match.group(1))):
            return match.group(0)
        items = (drop_ids(p) if drop & set(_ARXIV_ID.findall(p)) else p.strip()
                 for p in _SEPARATORS.split(match.group(1)))
        kept = [p for p in items if p]
        return "[" + ", ".join(kept) + "]" if any(_ARXIV_ID.search(p) for p in kept) else ""

    return _BRACKETS.sub(fix, text or "")
