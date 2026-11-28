"""Knowledge-base search (simple word scoring; fine for hundreds of articles, works on SQLite and Postgres)."""

import re

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .models import KbArticle, Person

STOP = {"the", "and", "for", "with", "that", "this", "from", "have", "not", "can", "cant", "how", "what", "why",
        "when", "my", "is", "it", "to", "a", "an", "of", "in", "on", "i", "me", "do", "does", "doesnt", "dont",
        "be", "or", "at", "by", "are", "was", "will", "you", "your", "our", "we"}


def visible_levels(user: Person | None) -> tuple[str, ...]:
    if user is not None and user.is_agent:
        return ("public", "signed_in", "agents")
    if user is not None:
        return ("public", "signed_in")
    return ("public",)


def can_view(a: KbArticle, user: Person | None) -> bool:
    if user is not None and user.is_agent:
        return True
    return a.state == "published" and a.visibility in visible_levels(user)


def words(q: str) -> list[str]:
    q = re.sub(r"(\w)-(\w)", r"\1\2", (q or "").lower())  # wi-fi → wifi, e-mail → email
    ws = [w for w in re.findall(r"[\w']+", q) if len(w) >= 2 and w.replace("'", "") not in STOP]
    return list(dict.fromkeys(ws))[:8]


def search(db: Session, q: str, user: Person | None, limit: int = 20, published_only: bool = True) -> list[KbArticle]:
    ws = words(q)
    stmt = select(KbArticle).where(KbArticle.visibility.in_(visible_levels(user)))
    if published_only or not (user and user.is_agent):
        stmt = stmt.where(KbArticle.state == "published")
    if not ws:
        return list(db.scalars(stmt.order_by(KbArticle.views.desc(), KbArticle.id.desc()).limit(limit)).all())
    conds = []
    for w in ws:
        like = f"%{w.replace('-', '')}%"
        # hyphens ignored on both sides, so "wifi" finds "Wi-Fi"
        conds += [func.replace(col, "-", "").ilike(like)
                  for col in (KbArticle.title, KbArticle.summary, KbArticle.body)] + [KbArticle.number.ilike(like)]
    rows = db.scalars(stmt.where(or_(*conds)).limit(400)).all()
    scored = []
    for a in rows:
        t, s, b = (x.lower().replace("-", "") for x in (a.title, a.summary or "", a.body or ""))
        score = sum((5 if w in t else 0) + (2 if w in s else 0) + min(3, b.count(w)) for w in ws)
        score += 10 if a.number.lower() in ws else 0
        hits = sum(1 for w in ws if w in t or w in s or w in b)
        scored.append((hits, score, a.views, a))
    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    return [a for *_, a in scored[:limit]]
