"""Companies a user follows (feature 7): their new matching jobs go to the top of the digest.

Stored per user (user_settings key "followed_companies") as display names; companies are
compared like the avoid lists (normalize.company_key), so "Acme Pvt Ltd" is "acme". Every
entry is shown on Settings and can be removed.
"""

from sqlalchemy.orm import Session

from jobhunter.normalize import company_key
from jobhunter.user_settings import get_user_setting, set_user_setting

KEY = "followed_companies"
MAX_FOLLOWED = 50
MAX_NAME = 100


def load_followed(session: Session, user_id: int) -> tuple[str, ...]:
    value = get_user_setting(session, user_id, KEY) or []
    if not isinstance(value, list):
        return ()
    return tuple(v for v in value if isinstance(v, str) and v.strip())


def is_followed(followed: tuple[str, ...], company: str) -> bool:
    key = company_key(company or "")
    return bool(key) and any(company_key(f) == key for f in followed)


def follow(session: Session, user_id: int, company: str) -> bool:
    """Add a company; False when it is blank, already followed or the list is full."""
    name = " ".join(company.split())[:MAX_NAME]
    followed = load_followed(session, user_id)
    if not company_key(name) or is_followed(followed, name) or len(followed) >= MAX_FOLLOWED:
        return False
    set_user_setting(session, user_id, KEY, [*followed, name])
    return True


def unfollow(session: Session, user_id: int, company: str) -> bool:
    followed = load_followed(session, user_id)
    key = company_key(company or "")
    kept = [f for f in followed if company_key(f) != key]
    if len(kept) == len(followed):
        return False
    set_user_setting(session, user_id, KEY, kept)
    return True
