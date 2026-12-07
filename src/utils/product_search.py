"""
Product search used by every product search box (shop products, stock, Stock In,
walk-in sale, warehouse stock, Stock Order, shop orders).

Two steps, so exact searches stay as precise as before:

1. Word search: the text is split into words and every word must be somewhere in
   the name, in any order ("tape royal big roll" finds "Royal Tape Big Roll").
2. Spelling fallback: only when step 1 finds nothing. Each word is scored with
   pg_trgm word_similarity against the name and the average must reach
   FUZZY_MIN_SCORE; only results close to the best one are kept and the best
   come first ("rayal tape big roll" finds "Royal Tape Big Roll").

Codes (barcode, SKU, article no) are never fuzzy: the whole text must be inside
the code, as before. Words with a digit (sizes, model numbers) or shorter than
3 letters are never fuzzy either: they must be in the name as typed.

Needs the pg_trgm extension (add_required_tables_in_database/add_product_search_trgm.py).
"""
import re
from dataclasses import dataclass
from typing import Any, List, Optional, Sequence

from sqlalchemy import and_, false, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

# Tuned on the real product names (2026-12-07): right product 0.60-0.83, others ~0.25
FUZZY_MIN_SCORE = 0.45
# Fuzzy results must be within this much of the best score (drops the weak tail)
FUZZY_BEST_GAP = 0.2
FUZZY_MIN_WORD_LEN = 3


@dataclass
class SearchFilter:
    condition: Any               # add to .where() of the list AND the count query
    rank: Optional[Any] = None   # set for spelling matches: order_by(rank.desc()) first

    def order(self, *existing):
        """order_by() arguments: best spelling match first, then the page's own order."""
        return ((self.rank.desc(),) if self.rank is not None else ()) + existing


def _words(term: str) -> List[str]:
    return [w for w in re.split(r"\s+", term.strip().lower()) if w]


def _fuzzy_word(word: str) -> bool:
    return len(word) >= FUZZY_MIN_WORD_LEN and not any(ch.isdigit() for ch in word)


async def product_search(
    db: AsyncSession,
    term: Optional[str],
    name_col,
    code_cols: Sequence = (),
    code_exact_cols: Sequence = (),
    scope: Sequence = (),
) -> Optional[SearchFilter]:
    """Filter for a search box. None when the box is empty (no filter).

    name_col: the product name column (word search + spelling fallback).
    code_cols: barcode / SKU / article no: whole text inside the code (never fuzzy).
    code_exact_cols: codes that must equal the whole text (never fuzzy).
    scope: the page's other conditions (branch, stock > 0, ...) so the spelling
    fallback only runs when the page itself would show nothing.
    """
    if not term or not term.strip():
        return None
    text = term.strip()
    words = _words(text)

    codes = [col.icontains(text, autoescape=True) for col in code_cols]
    codes += [col == text for col in code_exact_cols]
    words_match = and_(*[name_col.icontains(w, autoescape=True) for w in words])
    exact = or_(words_match, *codes)

    found = (await db.execute(select(name_col).where(*scope, exact).limit(1))).first()
    fuzzy_words = [w for w in words if _fuzzy_word(w)]
    if found or not fuzzy_words:
        return SearchFilter(exact)

    # Spelling fallback: average word_similarity of the fuzzy words, the other
    # words (numbers, short words) must still be in the name as typed.
    plain = [name_col.icontains(w, autoescape=True) for w in words if not _fuzzy_word(w)]
    score = sum(func.word_similarity(w, name_col) for w in fuzzy_words) / len(fuzzy_words)
    best = (await db.execute(select(func.max(score)).where(*scope, *plain))).scalar()
    if best is None or best < FUZZY_MIN_SCORE:
        return SearchFilter(false())
    # word_similarity is a 4-byte real: keep a hair below so the best one is never lost to rounding
    cutoff = max(FUZZY_MIN_SCORE, float(best) - FUZZY_BEST_GAP) - 1e-6
    return SearchFilter(and_(*plain, score >= cutoff), rank=score)
