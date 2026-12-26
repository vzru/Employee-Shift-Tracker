"""
The admin home. So far only its review list: clock-ins and clock-outs from
the app that someone should look at (app/review.py). The page's other
warnings, reminders and counts join it with the rest of the admin API.
"""

from __future__ import annotations

from datetime import date
from typing import Literal, Optional

from .. import repo, review
from ..timeutil import parse_iso
from .auth import Staff
from .errors import ApiError
from .route import api_router
from .schemas import ApiModel, LocalTime

router = api_router(prefix="/admin")


class ReviewItem(ApiModel):
    id: str
    kind: Literal["late_out_after_edit", "offline_punch_refused", "long_offline_pair"]
    punch_id: str
    employee_id: str
    name: str
    # The shift it's about, if there is one, and the week whose file holds it.
    shift_id: Optional[str]
    week_key: Optional[date]
    action: Literal["in", "out"]
    time: LocalTime
    device: str
    code: str
    created: LocalTime
    # What happened, in a sentence.
    text: str


class Home(ApiModel):
    review: list[ReviewItem]


class Dismissed(ApiModel):
    id: str


class DismissAnswer(ApiModel):
    result: Dismissed
    message: str
    view: Home


def _home() -> Home:
    names = repo.display_names(repo.load_employees())
    return Home(review=[
        ReviewItem(**{**row, "time": parse_iso(row["time"]), "created": parse_iso(row["created"])})
        for row in review.rows(names)])


@router.get("/home", operation_id="admin_home")
def home(role: Staff) -> Home:
    return _home()


@router.post("/review/{item_id}/dismiss", operation_id="admin_review_dismiss")
def dismiss(item_id: str, role: Staff) -> DismissAnswer:
    """Take an item off the review list. It changes no shift."""
    if not review.dismiss(item_id):
        raise ApiError(404, "not_found", review.GONE)
    return DismissAnswer(result=Dismissed(id=item_id), message=review.DISMISSED, view=_home())
