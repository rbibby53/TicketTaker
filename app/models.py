"""Database tables. All timestamps are naive UTC; dates (due dates) are plain calendar dates."""

import json
from datetime import date, datetime, timezone

from sqlalchemy import (Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Table, Text, Column,
                        UniqueConstraint, and_, or_, true)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# ------------------------------------------------------------------ vocabularies

KINDS = {"incident": "Incident", "request": "Request"}
KIND_PREFIX = {"incident": "INC", "request": "REQ"}

STATES = {
    "new": "New",
    "in_progress": "In progress",
    "on_hold": "On hold",
    "resolved": "Resolved",
    "closed": "Closed",
    "cancelled": "Cancelled",
}
OPEN_STATES = ("new", "in_progress", "on_hold")
DONE_STATES = ("resolved", "closed", "cancelled")

HOLD_REASONS = {
    "awaiting_requester": "Awaiting requester",
    "awaiting_vendor": "Awaiting vendor / parts",
    "awaiting_change": "Awaiting a scheduled change",
    "other": "Other",
}

RESOLUTION_CODES = {
    "solved": "Solved (fixed)",
    "workaround": "Solved (workaround)",
    "fulfilled": "Fulfilled",
    "no_fix": "Not solved (can't fix)",
    "duplicate": "Duplicate",
    "not_reproducible": "Couldn't reproduce",
    "user_error": "Answered / how-to",
}

LEVELS = {1: "High", 2: "Medium", 3: "Low"}
IMPACT_HELP = {1: "Many people / a whole service", 2: "A few people", 3: "Just me"}
URGENCY_HELP = {1: "Stopped: can't work around it", 2: "Slowed down", 3: "Whenever you can"}
PRIORITIES = {1: "1 - Critical", 2: "2 - High", 3: "3 - Moderate", 4: "4 - Low"}


def priority_for(impact: int, urgency: int) -> int:
    """ServiceNow-style matrix: impact + urgency → priority (1 critical … 4 low)."""
    s = int(impact) + int(urgency)
    return {2: 1, 3: 2, 4: 3}.get(s, 4)


PROJECT_STATES = {"planned": "Planned", "active": "Active", "on_hold": "On hold", "done": "Done",
                  "cancelled": "Cancelled"}
PROJECT_OPEN = ("planned", "active", "on_hold")
TASK_STATES = {"todo": "To do", "in_progress": "In progress", "blocked": "Blocked", "done": "Done",
               "cancelled": "Cancelled"}
TASK_OPEN = ("todo", "in_progress", "blocked")

KB_VISIBILITY = {"public": "Everyone (public)", "signed_in": "Signed-in people", "agents": "Agents only"}
KB_STATES = {"draft": "Draft", "published": "Published", "retired": "Retired"}

FIELD_TYPES = {
    "text": "Short text",
    "textarea": "Long text",
    "select": "Choice (dropdown)",
    "radio": "Choice (buttons)",
    "checkbox": "Yes / no",
    "multi": "Several choices",
    "date": "Date",
    "number": "Number",
    "email": "Email address",
    "url": "Link (URL)",
}


# ------------------------------------------------------------------ people

group_members = Table(
    "group_members",
    Base.metadata,
    Column("group_id", ForeignKey("groups.id", ondelete="CASCADE"), primary_key=True),
    Column("person_id", ForeignKey("people.id", ondelete="CASCADE"), primary_key=True),
)


class Person(Base):
    """Anyone we know about: signed-in users (sub set) and requesters from the public form (no sub)."""
    __tablename__ = "people"

    id: Mapped[int] = mapped_column(primary_key=True)
    email: Mapped[str | None] = mapped_column(String(320), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200), default="")  # what to call them: nickname, else full name
    full_name: Mapped[str | None] = mapped_column(String(200))  # the sign-in provider's `name`, whatever `name` shows
    sub: Mapped[str | None] = mapped_column(String(255), unique=True)
    username: Mapped[str | None] = mapped_column(String(150))
    is_agent: Mapped[bool] = mapped_column(Boolean, default=False)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    notify: Mapped[bool] = mapped_column(Boolean, default=True)
    is_bot: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0")  # the AI assistant's own account
    groups_json: Mapped[str] = mapped_column(Text, default="[]")
    last_login: Mapped[datetime | None] = mapped_column(DateTime)
    # When the sign-in provider last said this person signed out (back-channel logout), as a Unix time.
    # Sessions that began before it no longer count.
    signed_out_at: Mapped[float | None] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    groups: Mapped[list["Group"]] = relationship(secondary=group_members, back_populates="members")

    @property
    def label(self) -> str:
        return self.name or self.username or self.email or f"Person {self.id}"

    @property
    def other_name(self) -> str:
        """Their full name when they are shown by a nickname, else "". For agents and admins only."""
        full = self.full_name or ""
        return full if full.lower() != self.label.lower() else ""

    @property
    def label_full(self) -> str:
        return f"{self.label} ({self.other_name})" if self.other_name else self.label

    @classmethod
    def matches(cls, q: str):
        """SQL condition: every word of q is in the person's nickname, full name, username or email, so
        "Bobby", "Robert Bibby" and "Bobby Bibby" all find the same person."""
        cols = (cls.name, cls.full_name, cls.username, cls.email)
        return and_(true(), *[or_(*[c.icontains(w, autoescape=True) for c in cols]) for w in q.split()])

    @property
    def sso_groups(self) -> list[str]:
        try:
            return json.loads(self.groups_json or "[]")
        except ValueError:
            return []


class Group(Base):
    """Assignment group (a queue of work), e.g. Service Desk, Web Sites."""
    __tablename__ = "groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    description: Mapped[str] = mapped_column(Text, default="")
    email: Mapped[str] = mapped_column(String(320), default="")  # optional extra address to notify
    active: Mapped[bool] = mapped_column(Boolean, default=True)

    members: Mapped[list[Person]] = relationship(secondary=group_members, back_populates="groups")


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120), unique=True)
    group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id", ondelete="SET NULL"))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    sort: Mapped[int] = mapped_column(Integer, default=0)

    group: Mapped[Group | None] = relationship()


# ------------------------------------------------------------------ tickets


class Ticket(Base):
    __tablename__ = "tickets"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(20), default="incident")
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="SET NULL"))
    catalog_item_id: Mapped[int | None] = mapped_column(ForeignKey("catalog_items.id", ondelete="SET NULL"))
    variables_json: Mapped[str] = mapped_column(Text, default="[]")  # [{"label":…, "value":…}, …]
    requester_id: Mapped[int] = mapped_column(ForeignKey("people.id"))
    opened_by_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id", ondelete="SET NULL"))
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"))
    impact: Mapped[int] = mapped_column(Integer, default=3)
    urgency: Mapped[int] = mapped_column(Integer, default=3)
    priority: Mapped[int] = mapped_column(Integer, default=4, index=True)
    state: Mapped[str] = mapped_column(String(20), default="new", index=True)
    hold_reason: Mapped[str] = mapped_column(String(30), default="")
    resolution_code: Mapped[str] = mapped_column(String(30), default="")
    resolution_notes: Mapped[str] = mapped_column(Text, default="")
    watch_list: Mapped[str] = mapped_column(Text, default="")  # comma-separated emails
    source: Mapped[str] = mapped_column(String(20), default="portal")  # public | portal | agent
    access_salt: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    first_response_at: Mapped[datetime | None] = mapped_column(DateTime)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime)

    requester: Mapped[Person] = relationship(foreign_keys=[requester_id])
    opened_by: Mapped[Person | None] = relationship(foreign_keys=[opened_by_id])
    assignee: Mapped[Person | None] = relationship(foreign_keys=[assignee_id])
    group: Mapped[Group | None] = relationship()
    category: Mapped[Category | None] = relationship()
    catalog_item: Mapped["CatalogItem | None"] = relationship()
    project: Mapped["Project | None"] = relationship(back_populates="tickets")
    comments: Mapped[list["Comment"]] = relationship(back_populates="ticket", order_by="Comment.id",
                                                     cascade="all, delete-orphan")
    attachments: Mapped[list["Attachment"]] = relationship(back_populates="ticket", order_by="Attachment.id")
    slas: Mapped[list["TicketSla"]] = relationship(back_populates="ticket", order_by="TicketSla.id",
                                                   cascade="all, delete-orphan")
    tasks: Mapped[list["Task"]] = relationship(back_populates="ticket")
    triage: Mapped["TicketTriage | None"] = relationship(back_populates="ticket", uselist=False,
                                                         cascade="all, delete-orphan")

    @property
    def is_open(self) -> bool:
        return self.state in OPEN_STATES

    @property
    def variables(self) -> list[dict]:
        try:
            return json.loads(self.variables_json or "[]")
        except ValueError:
            return []

    @property
    def watchers(self) -> list[str]:
        return [e.strip().lower() for e in (self.watch_list or "").split(",") if e.strip()]


class Comment(Base):
    """A public comment (the requester sees it, and is emailed) or an internal work note."""
    __tablename__ = "comments"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    author_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    body: Mapped[str] = mapped_column(Text)
    internal: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    ticket: Mapped[Ticket | None] = relationship(back_populates="comments")
    task: Mapped["Task | None"] = relationship(back_populates="comments")
    author: Mapped[Person | None] = relationship()
    attachments: Mapped[list["Attachment"]] = relationship(back_populates="comment")


class Attachment(Base):
    __tablename__ = "attachments"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    comment_id: Mapped[int | None] = mapped_column(ForeignKey("comments.id", ondelete="SET NULL"))
    article_id: Mapped[int | None] = mapped_column(ForeignKey("kb_articles.id", ondelete="CASCADE"))
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"))
    filename: Mapped[str] = mapped_column(String(255))
    stored: Mapped[str] = mapped_column(String(255))
    size: Mapped[int] = mapped_column(Integer)
    content_type: Mapped[str] = mapped_column(String(120))
    sha256: Mapped[str] = mapped_column(String(64))
    internal: Mapped[bool] = mapped_column(Boolean, default=False)
    uploaded_by_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    ticket: Mapped[Ticket | None] = relationship(back_populates="attachments")
    comment: Mapped[Comment | None] = relationship(back_populates="attachments")
    article: Mapped["KbArticle | None"] = relationship(back_populates="attachments")
    task: Mapped["Task | None"] = relationship(back_populates="attachments")


class Activity(Base):
    __tablename__ = "activity"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id", ondelete="CASCADE"), index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    actor_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    actor: Mapped[Person | None] = relationship()


# ------------------------------------------------------------------ SLAs


class SlaDefinition(Base):
    __tablename__ = "sla_definitions"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(120))
    target: Mapped[str] = mapped_column(String(20))  # response | resolution
    kind: Mapped[str] = mapped_column(String(20), default="any")  # incident | request | any
    priority: Mapped[int] = mapped_column(Integer, default=0)  # 1..4, 0 = any
    minutes: Mapped[int] = mapped_column(Integer)
    schedule: Mapped[str] = mapped_column(String(20), default="business")  # business | 24x7
    active: Mapped[bool] = mapped_column(Boolean, default=True)


class TicketSla(Base):
    """One running SLA clock on a ticket. Elapsed time only counts while running (and, for
    business-hours SLAs, only inside business hours)."""
    __tablename__ = "ticket_slas"
    __table_args__ = (UniqueConstraint("ticket_id", "target"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    definition_id: Mapped[int | None] = mapped_column(ForeignKey("sla_definitions.id", ondelete="SET NULL"))
    target: Mapped[str] = mapped_column(String(20))
    name: Mapped[str] = mapped_column(String(120))
    schedule: Mapped[str] = mapped_column(String(20))
    duration_s: Mapped[int] = mapped_column(Integer)
    stage: Mapped[str] = mapped_column(String(20), default="running")  # running | paused | achieved | cancelled
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    resumed_at: Mapped[datetime | None] = mapped_column(DateTime)
    elapsed_s: Mapped[int] = mapped_column(Integer, default=0)  # counted time before resumed_at
    due_at: Mapped[datetime | None] = mapped_column(DateTime, index=True)
    warn_at: Mapped[datetime | None] = mapped_column(DateTime)
    warned: Mapped[bool] = mapped_column(Boolean, default=False)
    breached: Mapped[bool] = mapped_column(Boolean, default=False, index=True)
    breached_at: Mapped[datetime | None] = mapped_column(DateTime)
    stopped_at: Mapped[datetime | None] = mapped_column(DateTime)

    ticket: Mapped[Ticket] = relationship(back_populates="slas")


# ------------------------------------------------------------------ AI triage


class TicketTriage(Base):
    """A local model's suggestion for a ticket (see app/triage.py)."""
    __tablename__ = "ticket_triage"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), unique=True)
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending|done|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    waiting: Mapped[str] = mapped_column(String(120), default="")  # why it is paused, e.g. Plex using the GPU
    category_id: Mapped[int | None] = mapped_column(ForeignKey("categories.id", ondelete="SET NULL"))
    group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id", ondelete="SET NULL"))
    impact: Mapped[int | None] = mapped_column(Integer)
    urgency: Mapped[int | None] = mapped_column(Integer)
    reason: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(120), default="")
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str] = mapped_column(Text, default="")
    # the ticket's values when it was queued: auto mode only applies if nobody changed them since
    orig_category_id: Mapped[int | None] = mapped_column(Integer)
    orig_group_id: Mapped[int | None] = mapped_column(Integer)
    orig_impact: Mapped[int | None] = mapped_column(Integer)
    orig_urgency: Mapped[int | None] = mapped_column(Integer)
    notify_pending: Mapped[bool] = mapped_column(Boolean, default=False)  # auto mode holds the agent email
    service: Mapped[str] = mapped_column(String(20), default="")  # plex | website | other (ops integration)
    site: Mapped[str] = mapped_column(String(120), default="")  # site domain the ticket is about, if any
    decision: Mapped[str] = mapped_column(String(20), default="")  # "" | applied | dismissed | auto
    decided_by_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    decided_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    ticket: Mapped["Ticket"] = relationship(back_populates="triage")
    decided_by: Mapped["Person | None"] = relationship()


class AssistantReply(Base):
    """The assistant's work on a ticket: an automatic answer from a KB article ("answer") or a suggested reply
    for agents ("draft") with the evidence it was based on."""
    __tablename__ = "assistant_replies"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(20), default="draft")  # auto (answer + draft) | draft | answer
    status: Mapped[str] = mapped_column(String(20), default="pending", index=True)  # pending|done|failed|skipped
    waiting: Mapped[str] = mapped_column(String(200), default="")
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    body: Mapped[str] = mapped_column(Text, default="")  # draft reply to the requester (markdown)
    note: Mapped[str] = mapped_column(Text, default="")  # internal assessment for the agent
    evidence_json: Mapped[str] = mapped_column(Text, default="[]")  # [{id, type, title, detail, url}]
    cited_json: Mapped[str] = mapped_column(Text, default="[]")  # ids of the evidence the model relied on
    kb_article_id: Mapped[int | None] = mapped_column(ForeignKey("kb_articles.id", ondelete="SET NULL"))
    comment_id: Mapped[int | None] = mapped_column(ForeignKey("comments.id", ondelete="SET NULL"))
    decision: Mapped[str] = mapped_column(String(20), default="")  # "" | used | dismissed | answered
    model: Mapped[str] = mapped_column(String(120), default="")
    duration_ms: Mapped[int | None] = mapped_column(Integer)
    error: Mapped[str] = mapped_column(Text, default="")
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    kb_article: Mapped["KbArticle | None"] = relationship()

    @property
    def evidence(self) -> list[dict]:
        try:
            return json.loads(self.evidence_json or "[]")
        except ValueError:
            return []

    @property
    def cited(self) -> list[str]:
        try:
            return json.loads(self.cited_json or "[]")
        except ValueError:
            return []


class MonitorIssue(Base):
    """A problem the nightly or weekly check found, and the ticket opened for it (app/monitor.py, app/weekly.py)."""
    __tablename__ = "monitor_issues"

    id: Mapped[int] = mapped_column(primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(300), unique=True)
    scope: Mapped[str] = mapped_column(String(10), default="nightly")  # nightly | weekly: each run only clears its own
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="SET NULL"))
    detail: Mapped[str] = mapped_column(Text, default="")
    first_seen: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_seen: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    cleared_at: Mapped[datetime | None] = mapped_column(DateTime)


class RockyMessage(Base):
    """The admin console conversation with the assistant (Ask Rocky)."""
    __tablename__ = "rocky_messages"

    id: Mapped[int] = mapped_column(primary_key=True)
    person_id: Mapped[int] = mapped_column(ForeignKey("people.id", ondelete="CASCADE"), index=True)
    role: Mapped[str] = mapped_column(String(10))  # user | rocky
    kind: Mapped[str] = mapped_column(String(20), default="text")  # text | result | proposal
    text: Mapped[str] = mapped_column(Text, default="")
    data_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(20), default="")  # proposals: pending|running|done|failed|cancelled
    ops_run_id: Mapped[int | None] = mapped_column(ForeignKey("ops_runs.id", ondelete="SET NULL"))
    hidden: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

    @property
    def data(self) -> dict:
        try:
            return json.loads(self.data_json or "{}")
        except ValueError:
            return {}


class OpsRun(Base):
    """One troubleshooting action run on a server through the ops helper (see app/ops.py)."""
    __tablename__ = "ops_runs"

    id: Mapped[int] = mapped_column(primary_key=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="CASCADE"), index=True)
    target: Mapped[str] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(40))
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(20), default="running", index=True)  # running | ok | failed
    result_json: Mapped[str] = mapped_column(Text, default="{}")
    auto: Mapped[bool] = mapped_column(Boolean, default=False)
    started_by_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    started_by: Mapped["Person | None"] = relationship()

    @property
    def payload(self) -> dict:
        try:
            return json.loads(self.payload_json or "{}")
        except ValueError:
            return {}

    @property
    def result(self) -> dict:
        try:
            return json.loads(self.result_json or "{}")
        except ValueError:
            return {}


# ------------------------------------------------------------------ service catalog


class CatalogItem(Base):
    __tablename__ = "catalog_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    slug: Mapped[str] = mapped_column(String(80), unique=True)
    name: Mapped[str] = mapped_column(String(150))
    summary: Mapped[str] = mapped_column(String(300), default="")
    description: Mapped[str] = mapped_column(Text, default="")
    section: Mapped[str] = mapped_column(String(80), default="General")
    icon: Mapped[str] = mapped_column(String(16), default="")
    group_id: Mapped[int | None] = mapped_column(ForeignKey("groups.id", ondelete="SET NULL"))
    fields_json: Mapped[str] = mapped_column(Text, default="[]")
    public: Mapped[bool] = mapped_column(Boolean, default=True)  # False = sign-in required
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    default_urgency: Mapped[int] = mapped_column(Integer, default=3)
    sort: Mapped[int] = mapped_column(Integer, default=0)

    group: Mapped[Group | None] = relationship()

    @property
    def fields(self) -> list[dict]:
        try:
            return json.loads(self.fields_json or "[]")
        except ValueError:
            return []


# ------------------------------------------------------------------ knowledge base


class KbArticle(Base):
    __tablename__ = "kb_articles"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    title: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str] = mapped_column(String(400), default="")
    body: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(80), default="General")
    visibility: Mapped[str] = mapped_column(String(20), default="public")
    state: Mapped[str] = mapped_column(String(20), default="draft")
    author_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    views: Mapped[int] = mapped_column(Integer, default=0)
    helpful_yes: Mapped[int] = mapped_column(Integer, default=0)
    helpful_no: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(DateTime)

    author: Mapped[Person | None] = relationship()
    attachments: Mapped[list[Attachment]] = relationship(back_populates="article")


# ------------------------------------------------------------------ projects


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    name: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(20), default="active")
    owner_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    start_date: Mapped[date | None] = mapped_column(Date)
    due_date: Mapped[date | None] = mapped_column(Date)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)

    owner: Mapped[Person | None] = relationship()
    tasks: Mapped[list["Task"]] = relationship(back_populates="project", order_by="Task.sort, Task.id")
    tickets: Mapped[list[Ticket]] = relationship(back_populates="project")


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(primary_key=True)
    number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    project_id: Mapped[int | None] = mapped_column(ForeignKey("projects.id", ondelete="SET NULL"), index=True)
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="SET NULL"), index=True)
    title: Mapped[str] = mapped_column(String(200))
    description: Mapped[str] = mapped_column(Text, default="")
    state: Mapped[str] = mapped_column(String(20), default="todo", index=True)
    priority: Mapped[int] = mapped_column(Integer, default=3)
    assignee_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    created_by_id: Mapped[int | None] = mapped_column(ForeignKey("people.id"))
    due_date: Mapped[date | None] = mapped_column(Date)
    sort: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime)

    project: Mapped[Project | None] = relationship(back_populates="tasks")
    ticket: Mapped[Ticket | None] = relationship(back_populates="tasks")
    assignee: Mapped[Person | None] = relationship(foreign_keys=[assignee_id])
    created_by: Mapped[Person | None] = relationship(foreign_keys=[created_by_id])
    comments: Mapped[list[Comment]] = relationship(back_populates="task", order_by="Comment.id",
                                                   cascade="all, delete-orphan")
    attachments: Mapped[list[Attachment]] = relationship(back_populates="task")

    @property
    def is_open(self) -> bool:
        return self.state in TASK_OPEN


# ------------------------------------------------------------------ plumbing


class Counter(Base):
    __tablename__ = "counters"

    prefix: Mapped[str] = mapped_column(String(10), primary_key=True)
    value: Mapped[int] = mapped_column(Integer, default=1000)


class OutboxMail(Base):
    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(primary_key=True)
    to_addr: Mapped[str] = mapped_column(String(320), index=True)
    subject: Mapped[str] = mapped_column(String(300))
    text: Mapped[str] = mapped_column(Text)
    html: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)  # queued|sent|failed|skipped
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str] = mapped_column(Text, default="")
    ticket_id: Mapped[int | None] = mapped_column(ForeignKey("tickets.id", ondelete="SET NULL"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    next_try_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(DateTime)


class AppSetting(Base):
    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value: Mapped[str] = mapped_column(Text, default="null")
