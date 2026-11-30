"""SQLAlchemy persistence for conference records.

Provides the ORM model, engine wiring, and idempotent upsert/query helpers. The
same ORM runs against SQLite (local) or any SQLAlchemy backend with only a
connection-string change.

Idempotency: rows are keyed on ``Conference.id`` (the slug of the name), so
re-running discovery updates the existing series row in place rather than
inserting a duplicate. This is what lets a daily refresh roll a newly announced
edition's dates into the "upcoming" columns without creating a second RSNA row.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Iterable, List, Optional

from sqlalchemy import (
    Boolean,
    Date,
    Float,
    Integer,
    String,
    Text,
    create_engine,
    func,
    select,
    text,
)
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from conference_agent.config import DEFAULT_DATABASE_URL
from conference_agent.deadline_time import (
    KINDS,
    normalize_time,
    normalize_timezone,
    parse_legacy_deadline_time,
)
from conference_agent.models import (
    EDITION_SUFFIXES,
    HISTORY_KINDS,
    Conference,
    RemoteOption,
    is_structured_cost,
    latest_acceptance,
    merge_acceptance_rates,
    name_id,
    normalize_archival,
    normalize_categories,
    normalize_ccf_rank,
    normalize_core_rank,
    normalize_cost,
    normalize_formats,
    normalize_guidelines,
    normalize_registration,
    normalize_subcategories,
    same_cost,
    size_for_attendance,
)


class Base(DeclarativeBase):
    pass


class ConferenceRow(Base):
    """ORM mapping of one conference series (see :class:`Conference`)."""

    __tablename__ = "conferences"

    # Natural primary key: the slug of the name (Conference.id / models.name_id).
    # Series are indexed by name; two may share an acronym.
    id: Mapped[str] = mapped_column(String, primary_key=True)
    acronym: Mapped[str] = mapped_column(String, nullable=False)
    name: Mapped[str] = mapped_column(Text, nullable=False)
    # One or more granular subcategory tags as a comma-joined string (e.g.
    # "radiology, machine learning"). Stored as a single column so substring
    # (``ilike``) matching in the boolean search and the per-field refresh treats
    # any tag uniformly; the ``Conference`` model splits it back into a list. See
    # ``normalize_subcategories``.
    subcategory: Mapped[str] = mapped_column(String, index=True, nullable=False)
    # Broad top-level category (usually one or more of ``models.CATEGORIES``,
    # though a custom one is kept) as a comma-joined string. An input like
    # ``subcategory``, set independently of it. NULL when none is recorded.
    category: Mapped[Optional[str]] = mapped_column(String, index=True)

    prior_abstract_deadline: Mapped[Optional[Date]] = mapped_column(Date)
    # Second, later abstract deadline of the edition -- a poster-only deadline
    # when the main one is talk-only, or a late-breaking / late-poster round.
    # See ``Conference.upcoming_late_abstract_deadline``. NULL for the majority
    # of series, which publish a single abstract deadline.
    prior_late_abstract_deadline: Mapped[Optional[Date]] = mapped_column(Date)
    prior_paper_deadline: Mapped[Optional[Date]] = mapped_column(Date)
    # Acceptance decision (author notification) date of the edition.
    prior_decision_deadline: Mapped[Optional[Date]] = mapped_column(Date)
    prior_start_date: Mapped[Optional[Date]] = mapped_column(Date)
    prior_end_date: Mapped[Optional[Date]] = mapped_column(Date)
    # Registration is free text (windows like "Early bird: ...; Regular: ..."),
    # not a date -- a meeting may publish several windows, only an opening date, or
    # nothing at all, so a single Date column cannot represent it. Stored as text;
    # there is consequently no derived registration month.
    prior_registration: Mapped[Optional[str]] = mapped_column(Text)
    # Location and cost are per edition too (see ``Conference.upcoming_location``).
    prior_location: Mapped[Optional[str]] = mapped_column(Text)
    prior_cost: Mapped[Optional[str]] = mapped_column(Text)

    upcoming_abstract_deadline: Mapped[Optional[Date]] = mapped_column(Date)
    upcoming_late_abstract_deadline: Mapped[Optional[Date]] = mapped_column(Date)
    upcoming_paper_deadline: Mapped[Optional[Date]] = mapped_column(Date)
    upcoming_decision_deadline: Mapped[Optional[Date]] = mapped_column(Date)
    upcoming_start_date: Mapped[Optional[Date]] = mapped_column(Date, index=True)
    upcoming_end_date: Mapped[Optional[Date]] = mapped_column(Date)
    upcoming_registration: Mapped[Optional[str]] = mapped_column(Text)
    upcoming_location: Mapped[Optional[str]] = mapped_column(Text)
    upcoming_cost: Mapped[Optional[str]] = mapped_column(Text)
    # The series meets in the same place every edition, so a prior edition's
    # location is shown as current. NULL on rows predating the column = false.
    stable_location: Mapped[Optional[bool]] = mapped_column(Boolean)
    # Commercial airports near the displayed location (``displayed_location``),
    # one "CODE | Name | N mi[ | minor]" line each, nearest by road first (``airports``
    # module). Derived from the location by ``airports.refresh_airports``; never
    # entered by hand or researched by discovery. ``airports_location`` is the location
    # they were found for and ``location_venue`` whether it geocoded to a specific
    # place rather than a city; ``_sync_airports`` clears all three when the
    # location changes, so a stale list is never shown and the next lookup
    # re-runs. NULL when not (yet) looked up.
    airports: Mapped[Optional[str]] = mapped_column(Text)
    airports_location: Mapped[Optional[str]] = mapped_column(Text)
    location_venue: Mapped[Optional[bool]] = mapped_column(Boolean)

    url: Mapped[Optional[str]] = mapped_column(Text)
    remote_option: Mapped[Optional[str]] = mapped_column(String, index=True)
    # Submission/presentation formats offered (abstract, paper, poster, oral) as a
    # comma-joined string, mirroring ``subcategory``. Stored as one column so the
    # boolean search can substring-match any format uniformly; the ``Conference``
    # model splits it back into a list. Indexed for that filtering; NULL when unknown.
    format: Mapped[Optional[str]] = mapped_column(String, index=True)
    # Published CS venue rankings (``models.CCF_RANKS`` / ``CORE_RANKS``), filled
    # from the official lists by ``scripts/fill_rankings.py``; NULL when unlisted.
    ccf_rank: Mapped[Optional[str]] = mapped_column(String, index=True)
    core_rank: Mapped[Optional[str]] = mapped_column(String, index=True)
    # Whether accepted submissions are published in archival proceedings
    # (``Conference.archival``): true, false (non-archival), or NULL (unknown).
    # A survey that reports none keeps the stored value.
    archival: Mapped[Optional[bool]] = mapped_column(Boolean, index=True)
    # Time of day (24-hour HH:MM) and zone each deadline kind closes at -- the
    # stored source of truth (see ``Conference.abstract_time`` etc.). Per series,
    # not per edition; the deadline columns themselves stay pure dates.
    abstract_time: Mapped[Optional[str]] = mapped_column(String)
    abstract_timezone: Mapped[Optional[str]] = mapped_column(String)
    late_abstract_time: Mapped[Optional[str]] = mapped_column(String)
    late_abstract_timezone: Mapped[Optional[str]] = mapped_column(String)
    paper_time: Mapped[Optional[str]] = mapped_column(String)
    paper_timezone: Mapped[Optional[str]] = mapped_column(String)
    # The user-facing "Deadline time" text, *derived* from the six columns above
    # (``Conference.deadline_time``) -- like ``size`` it is stored
    # denormalized so search and the table can use it as a column, and is only ever
    # written by the derivation, never accepted as input.
    deadline_time: Mapped[Optional[str]] = mapped_column(Text)
    # Observed deadline extensions per deadline kind, one "MM/DD/YYYY – MM/DD/YYYY"
    # (original – extended) line each, newline-separated. Derived on write by
    # ``_record_extensions`` when an update moves a deadline of the same edition
    # later; never accepted as input, never researched by discovery, and not
    # exported to the web table, API, or CSV. Entries more than
    # ``EXTENSION_RETENTION_YEARS`` old are dropped. NULL when none was observed.
    abstract_deadline_extension: Mapped[Optional[str]] = mapped_column(Text)
    late_abstract_deadline_extension: Mapped[Optional[str]] = mapped_column(Text)
    paper_deadline_extension: Mapped[Optional[str]] = mapped_column(Text)
    # Past deadlines per kind beyond the two edition slots: newline-separated
    # ISO dates, most recent first, without duplicates. A date is archived here
    # by ``_archive_deadlines`` when its edition leaves the prior / upcoming
    # slots (``roll_past_editions`` or a write that moves in a newer edition),
    # and dates entered by hand (``add``'s ``past_deadlines``) are added. The
    # table's Past column is this history plus the prior edition's deadline
    # plus an upcoming one that has passed (``past_deadlines``). NULL when none.
    abstract_deadline_history: Mapped[Optional[str]] = mapped_column(Text)
    late_abstract_deadline_history: Mapped[Optional[str]] = mapped_column(Text)
    paper_deadline_history: Mapped[Optional[str]] = mapped_column(Text)
    decision_deadline_history: Mapped[Optional[str]] = mapped_column(Text)
    # Earlier editions beyond the two edition slots: one
    # "START | END | LOCATION" line each (ISO dates; END and LOCATION may be
    # blank), most recent first, one line per edition. Archived by
    # ``_archive_deadlines`` when an edition leaves the slots, added by hand
    # (``add``'s ``past_editions``), and filled by the history pass
    # (``discover --history``). The table's Past conference dates and Past
    # locations columns are this history plus the prior edition plus an
    # upcoming one that has ended (``past_editions``). NULL when none.
    edition_history: Mapped[Optional[str]] = mapped_column(Text)
    # Published acceptance statistics, one "YEAR | ACCEPTED/SUBMITTED | SOURCE"
    # (or "YEAR | RATE% | SOURCE") line per year, most recent first (see
    # ``models.parse_acceptance_rates``). ``acceptance_rate`` is the most recent
    # year's rate in percent, derived on write (like ``size``) so search and
    # sorting can use it as a column. NULL when none is recorded.
    acceptance_rates: Mapped[Optional[str]] = mapped_column(Text)
    acceptance_rate: Mapped[Optional[float]] = mapped_column(Float, index=True)
    # Attendance is the objective input; ``size`` is the bucket derived from it
    # (see ``models.size_for_attendance``). ``size`` is stored denormalized so the
    # search/filter machinery can query it as a column, but it is only ever set by
    # the bucketing function on write -- never accepted as input -- so it can never
    # drift from the attendance figure. ``attendance_source`` is provenance kept
    # internal (it is not returned by the public API/CSV).
    attendance: Mapped[Optional[int]] = mapped_column(Integer, index=True)
    attendance_year: Mapped[Optional[int]] = mapped_column(Integer)
    attendance_source: Mapped[Optional[str]] = mapped_column(Text)
    size: Mapped[Optional[str]] = mapped_column(String, index=True)
    notes: Mapped[Optional[str]] = mapped_column(Text)
    # Abstract / full-paper submission requirements: free text (a paragraph or
    # "- " bullet lines), per series. See ``Conference.abstract_guidelines``.
    abstract_guidelines: Mapped[Optional[str]] = mapped_column(Text)
    paper_guidelines: Mapped[Optional[str]] = mapped_column(Text)
    # The date the guidelines pass (``discover --guidelines``) last researched
    # this row: row-level scheduling state like ``last_checked``, not on the
    # model. NULL means never researched.
    guidelines_checked: Mapped[Optional[Date]] = mapped_column(Date)
    # Likewise for the registration pass (``discover --registration``).
    registration_checked: Mapped[Optional[Date]] = mapped_column(Date)
    # Likewise for the past-editions pass (``discover --history``).
    history_checked: Mapped[Optional[Date]] = mapped_column(Date)

    # Bookkeeping for the per-conference auto-check policy (``refresh`` module):
    # the date discovery last covered this row. ``None`` means never checked,
    # which makes a newly added row eligible for an initial pass. Not part of
    # the ``Conference`` model -- it is row-level scheduling state, not conference
    # data -- so the conversion helpers below deliberately leave it untouched.
    last_checked: Mapped[Optional[Date]] = mapped_column(Date)
    # Page-watch state (``refresh.run_watch``), also row-level scheduling state:
    # the fingerprint of the dates on the row's official pages as of the last
    # agent run (or first observation), and the date those pages were last
    # fetched. A changed fingerprint is what triggers an agent run.
    watch_fingerprint: Mapped[Optional[str]] = mapped_column(String)
    watch_checked: Mapped[Optional[Date]] = mapped_column(Date)
    # The link the stored fingerprint was taken from. A refresh may replace the
    # official link (e.g. with a year-specific site), and a fingerprint of the
    # old page says nothing about the new one, so a changed link re-baselines
    # instead of counting as a change.
    watch_url: Mapped[Optional[str]] = mapped_column(Text)
    # The series' OpenReview venue id with the year replaced by ``{year}``
    # (e.g. "ICLR.cc/{year}/Conference"), or "none" when the series must not be
    # linked. Set by ``openreview_source.link_series`` (or by hand with
    # ``discover --openreview-link``); NULL means not linked yet. Row-level
    # bookkeeping like the watch columns: not on the model, not exported.
    openreview_venue: Mapped[Optional[str]] = mapped_column(Text)

    # Derived month-of-year fields (1-12), stored as real columns so they exist in
    # the database file itself (browsable/queryable outside the ORM). Like ``size``
    # they are denormalized but never accepted as input:
    # ``_apply_model_to_row`` writes each from the ``Conference`` model's matching
    # ``*_month`` property -- the month of the upcoming date, falling back to the
    # prior one -- so they cannot drift from the dates. ``recompute_months``
    # re-derives them all in place (e.g. to backfill rows stored before the columns
    # existed). NULL when the underlying date is unset.
    conference_month: Mapped[Optional[int]] = mapped_column(Integer)
    abstract_month: Mapped[Optional[int]] = mapped_column(Integer)
    late_abstract_month: Mapped[Optional[int]] = mapped_column(Integer)
    paper_month: Mapped[Optional[int]] = mapped_column(Integer)

    # Fields discovery may not change for this series: comma-joined stored
    # column names (e.g. "url, subcategory, format"). Set by hand with
    # ``add --pin`` / ``--unpin``; manual edits still apply. See
    # ``PINNABLE_FIELDS`` and ``_restore_pins``. NULL when nothing is pinned.
    pinned: Mapped[Optional[str]] = mapped_column(Text)


# The dates the stored month columns are derived from, each preferring the
# upcoming edition over the prior. Exposed at module scope so the sort code can
# reuse them as month-sort tie-breakers without duplicating the coalesce logic.
conference_date_expr = func.coalesce(
    ConferenceRow.upcoming_start_date, ConferenceRow.prior_start_date
)
abstract_date_expr = func.coalesce(
    ConferenceRow.upcoming_abstract_deadline, ConferenceRow.prior_abstract_deadline
)
late_abstract_date_expr = func.coalesce(
    ConferenceRow.upcoming_late_abstract_deadline,
    ConferenceRow.prior_late_abstract_deadline,
)
paper_date_expr = func.coalesce(
    ConferenceRow.upcoming_paper_deadline, ConferenceRow.prior_paper_deadline
)
# Registration is free text (see ``ConferenceRow.prior_registration``), so unlike
# the deadline/date fields it has no coalesced date expression and no derived
# month column.

# The stored derived-month columns. ``get_engine`` backfills them when a
# pre-existing database is missing any one of them (see ``recompute_months``).
_MONTH_COLUMNS = frozenset(
    {"conference_month", "abstract_month", "late_abstract_month", "paper_month"}
)


class IdAliasRow(Base):
    """A former id of a series and the id it moved to.

    Ids are derived from names, so an id changes when a series is renamed (and
    every id changed once, when rows moved from acronym ids to name ids). Calendar
    UIDs, stored email subscriptions, the subscriber snapshot, and published
    ``/c/<id>/`` URLs may still carry a former id; :func:`resolve_id` follows
    these rows (possibly a chain) to the current one.
    """

    __tablename__ = "id_aliases"

    old_id: Mapped[str] = mapped_column(String, primary_key=True)
    new_id: Mapped[str] = mapped_column(String, nullable=False)


# --- Deadline extensions ---------------------------------------------------

# A later date for the same edition's deadline counts as an extension only when
# it moves the deadline by at most this many days (a larger jump is a new
# edition or a correction) ...
EXTENSION_MAX_DAYS = 120
# ... and is observed no earlier than this many days before the original
# deadline (extensions are announced near the deadline; a change seen months
# ahead is far more likely a corrected date than an extension).
EXTENSION_NOTICE_DAYS = 60
# Entries whose extended date is older than this are dropped on write.
EXTENSION_RETENTION_YEARS = 5
_EXTENSION_DATE_FORMAT = "%m/%d/%Y"
_EXTENSION_SEPARATOR = " – "


def _extension_snapshot(row: "ConferenceRow") -> dict:
    """The row's upcoming deadlines and start date, taken before a write."""
    snap = {k: getattr(row, f"upcoming_{k}_deadline") for k in KINDS}
    snap["start"] = row.upcoming_start_date
    return snap


def _extension_line_date(line: str) -> "date | None":
    """The extended (last) date of one extension entry, or None if unreadable."""
    from datetime import datetime

    try:
        text_ = line.rsplit(_EXTENSION_SEPARATOR, 1)[-1].strip()
        return datetime.strptime(text_, _EXTENSION_DATE_FORMAT).date()
    except ValueError:
        return None


def _prune_extensions(value: "str | None", today: date) -> "str | None":
    """Drop blank, duplicate, and expired entries; None when nothing is left."""
    cutoff = extension_cutoff(today)
    kept: List[str] = []
    for line in (value or "").splitlines():
        line = line.strip()
        if not line or line in kept:
            continue
        extended = _extension_line_date(line)
        if extended is not None and extended < cutoff:
            continue
        kept.append(line)
    return "\n".join(kept) or None


def _record_extensions(
    row: "ConferenceRow", before: dict, today: Optional[date] = None
) -> bool:
    """Append any deadline extension the write just made; prune old entries.

    A deadline was extended when the upcoming edition is the same one as before
    the write (its start date did not move by more than ``NEW_EDITION_GAP_DAYS``)
    and its deadline moved later by at most ``EXTENSION_MAX_DAYS``, observed no
    earlier than ``EXTENSION_NOTICE_DAYS`` before the original deadline. Returns
    whether any extension column changed.
    """
    today = today or date.today()
    old_start, new_start = before.get("start"), row.upcoming_start_date
    same_edition = not (
        old_start and new_start
        and abs((new_start - old_start).days) > NEW_EDITION_GAP_DAYS
    )
    changed = False
    for kind in KINDS:
        column = f"{kind}_deadline_extension"
        value = getattr(row, column)
        old, new = before.get(kind), getattr(row, f"upcoming_{kind}_deadline")
        if (
            same_edition
            and old and new
            and 0 < (new - old).days <= EXTENSION_MAX_DAYS
            and (old - today).days <= EXTENSION_NOTICE_DAYS
        ):
            line = (
                f"{old.strftime(_EXTENSION_DATE_FORMAT)}{_EXTENSION_SEPARATOR}"
                f"{new.strftime(_EXTENSION_DATE_FORMAT)}"
            )
            value = f"{value}\n{line}" if value else line
        value = _prune_extensions(value, today)
        if value != getattr(row, column):
            setattr(row, column, value)
            changed = True
    return changed


def extension_cutoff(today: Optional[date] = None) -> date:
    """The oldest extended date kept: ``EXTENSION_RETENTION_YEARS`` before today."""
    today = today or date.today()
    try:
        return today.replace(year=today.year - EXTENSION_RETENTION_YEARS)
    except ValueError:  # Feb 29
        return today.replace(year=today.year - EXTENSION_RETENTION_YEARS, day=28)


def parse_deadline_extensions(value) -> List[tuple]:
    """Parse entered extension history into ``(kind, original, extended)`` tuples.

    ``value`` is a list of ``{"type", "original", "extended"}`` objects (the
    ``add --json`` / website form shape), a list of ``[TYPE, ORIGINAL,
    EXTENDED]`` triples (the repeated flag), or text with one ``TYPE ORIGINAL
    EXTENDED`` entry per line or per ``;`` (a CSV cell). TYPE is abstract, late
    abstract, or paper; the dates are ISO ``YYYY-MM-DD``. Raises ``ValueError``
    on an unknown type, an unreadable date, or an extended date that is not
    after the original.
    """
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        value = [part.split() for part in re.split(r"[;\n]", value) if part.strip()]
    if isinstance(value, dict):
        value = [value]
    entries = []
    for item in value:
        if isinstance(item, dict):
            parts = [item.get("type") or item.get("kind"), item.get("original"), item.get("extended")]
        else:
            parts = list(item)
            # "late abstract 2026-01-05 2026-01-12" splits the type in two.
            if len(parts) == 4 and str(parts[0]).lower() == "late":
                parts = [f"{parts[0]}_{parts[1]}", *parts[2:]]
        if len(parts) != 3 or not all(parts):
            raise ValueError(
                f"deadline extension {item!r}: give a type, an original date, and an extended date."
            )
        kind = re.sub(r"[\s-]+", "_", str(parts[0]).strip().lower()).removesuffix("_deadline")
        if kind not in KINDS:
            raise ValueError(
                f"deadline extension type '{parts[0]}' must be one of: "
                + ", ".join(k.replace("_", " ") for k in KINDS) + "."
            )
        try:
            original, extended = (_coerce_date(p) for p in parts[1:])
        except ValueError:
            raise ValueError(
                f"deadline extension {item!r}: dates must be YYYY-MM-DD."
            ) from None
        if extended <= original:
            raise ValueError(
                f"deadline extension {original} – {extended}: the extended date must "
                "be after the original."
            )
        entries.append((kind, original, extended))
    return entries


def _add_extensions(row: "ConferenceRow", entries, today: Optional[date] = None) -> bool:
    """Append entered extension entries to the row's history; prune old ones."""
    today = today or date.today()
    changed = False
    for kind, original, extended in parse_deadline_extensions(entries):
        column = f"{kind}_deadline_extension"
        line = (
            f"{original.strftime(_EXTENSION_DATE_FORMAT)}{_EXTENSION_SEPARATOR}"
            f"{extended.strftime(_EXTENSION_DATE_FORMAT)}"
        )
        current = getattr(row, column)
        value = _prune_extensions(f"{current}\n{line}" if current else line, today)
        if value != current:
            setattr(row, column, value)
            changed = True
    return changed


# --- Past deadline history -------------------------------------------------

HISTORY_COLUMNS = tuple(f"{kind}_deadline_history" for kind in HISTORY_KINDS)


def parse_deadline_history(value) -> List[date]:
    """The dates of a stored history value (or a list), most recent first, unique.

    Unreadable entries are skipped.
    """
    if value in (None, ""):
        return []
    items = re.split(r"[;\n,\s]+", value) if isinstance(value, str) else list(value)
    dates: set = set()
    for item in items:
        try:
            parsed = _coerce_date(item)
        except (TypeError, ValueError):
            continue
        if parsed is not None:
            dates.add(parsed)
    return sorted(dates, reverse=True)


def format_deadline_history(dates) -> Optional[str]:
    """Stored form of a set of dates: ISO lines, most recent first; None if empty."""
    return "\n".join(d.isoformat() for d in parse_deadline_history(dates)) or None


def _value(row, field):
    """A field of an ORM row or a serialized row dict, as a date when it is one."""
    value = row.get(field) if isinstance(row, dict) else getattr(row, field, None)
    if isinstance(value, str) and field.endswith(("_deadline", "_date")):
        try:
            return _coerce_date(value)
        except ValueError:
            return None
    return value


def upcoming_deadline(row, kind: str, today: Optional[date] = None) -> Optional[date]:
    """The upcoming edition's ``kind`` deadline while it is still ahead, else None.

    ``row`` is an ORM row or a serialized row dict. A deadline counts as passed
    from the day after it (the browser judges the exact instant from the time
    and zone; see ``deadlineInstant`` in ``calendar.js``).
    """
    today = today or date.today()
    value = _value(row, f"upcoming_{kind}_deadline")
    return value if value is not None and value >= today else None


def past_deadlines(row, kind: str, today: Optional[date] = None) -> List[date]:
    """Every known past ``kind`` deadline, most recent first, without duplicates.

    The stored history, the prior edition's deadline, and the upcoming edition's
    deadline once it has passed (see :func:`upcoming_deadline`).
    """
    today = today or date.today()
    dates = parse_deadline_history(_value(row, f"{kind}_deadline_history"))
    prior = _value(row, f"prior_{kind}_deadline")
    if prior is not None:
        dates.append(prior)
    upcoming = _value(row, f"upcoming_{kind}_deadline")
    if upcoming is not None and upcoming < today:
        dates.append(upcoming)
    return parse_deadline_history(dates)


def _history_snapshot(row: "ConferenceRow") -> dict:
    """The row's edition deadlines and start dates, taken before a write."""
    return {
        f"{edition}_{field}": getattr(row, f"{edition}_{field}")
        for edition in ("prior", "upcoming")
        for field in (
            *(f"{k}_deadline" for k in HISTORY_KINDS), "start_date", "end_date", "location",
        )
    }


def _archive_deadlines(
    row: "ConferenceRow", before: dict, today: Optional[date] = None
) -> bool:
    """Keep the past deadlines a write moved out of the edition slots.

    A deadline held before the write (prior or upcoming) is added to its kind's
    history when it has passed, no slot holds it any more, and its edition is
    gone too: no slot still holds a meeting starting within
    ``NEW_EDITION_GAP_DAYS`` of its edition's start (or, when a start is
    unknown, a same-kind deadline within that many days of it). A date that
    left while its edition stayed was a correction, so it is dropped. Returns
    whether any history column changed.

    The editions themselves are kept the same way in ``edition_history``: an
    edition held before the write whose meeting has started, and that no slot
    holds any more (no slot starts within ``NEW_EDITION_GAP_DAYS`` of it), is
    added with its dates and location.
    """
    today = today or date.today()
    gap = NEW_EDITION_GAP_DAYS
    changed = _archive_editions(row, before, today)
    for kind in HISTORY_KINDS:
        column = f"{kind}_deadline_history"
        current = {
            getattr(row, f"{edition}_{kind}_deadline") for edition in ("prior", "upcoming")
        }
        archived = []
        for edition in ("prior", "upcoming"):
            old = before.get(f"{edition}_{kind}_deadline")
            if old is None or old >= today or old in current:
                continue
            old_start = before.get(f"{edition}_start_date")
            same_edition = False
            for slot in ("prior", "upcoming"):
                new_start = getattr(row, f"{slot}_start_date")
                new_date = getattr(row, f"{slot}_{kind}_deadline")
                if old_start and new_start:
                    same_edition = abs((new_start - old_start).days) <= gap
                elif new_date is not None:
                    same_edition = abs((new_date - old).days) <= gap
                if same_edition:
                    break
            if not same_edition:
                archived.append(old)
        if archived:
            value = format_deadline_history(
                [*parse_deadline_history(getattr(row, column)), *archived]
            )
            if value != getattr(row, column):
                setattr(row, column, value)
                changed = True
    return changed


def parse_past_deadlines(value) -> List[tuple]:
    """Parse entered past deadlines into ``(kind, date)`` tuples.

    ``value`` is a list of ``{"type", "date"}`` objects (the ``add --json`` /
    website form shape), a list of ``[TYPE, DATE]`` pairs (the repeated flag),
    or text with one ``TYPE DATE`` entry per line or per ``;`` (a CSV cell).
    TYPE is abstract, late abstract, paper, or decision; the date is ISO
    ``YYYY-MM-DD``. Raises ``ValueError`` on an unknown type or an unreadable date.
    """
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        value = [part.split() for part in re.split(r"[;\n]", value) if part.strip()]
    if isinstance(value, dict):
        value = [value]
    entries = []
    for item in value:
        if isinstance(item, dict):
            parts = [item.get("type") or item.get("kind"), item.get("date")]
        else:
            parts = list(item)
            # "late abstract 2025-01-05" / "decision date 2025-03-01" split
            # the type in two.
            if len(parts) == 3:
                parts = [f"{parts[0]}_{parts[1]}", parts[2]]
        if len(parts) != 2 or not all(parts):
            raise ValueError(f"past deadline {item!r}: give a type and a date.")
        kind = re.sub(r"[\s-]+", "_", str(parts[0]).strip().lower())
        kind = kind.removesuffix("_deadline").removesuffix("_date")
        kind = {"notification": "decision"}.get(kind, kind)
        if kind not in HISTORY_KINDS:
            raise ValueError(
                f"past deadline type '{parts[0]}' must be one of: "
                + ", ".join(k.replace("_", " ") for k in HISTORY_KINDS) + "."
            )
        try:
            when = _coerce_date(parts[1])
        except ValueError:
            raise ValueError(f"past deadline {item!r}: the date must be YYYY-MM-DD.") from None
        entries.append((kind, when))
    return entries


def _add_past_deadlines(row: "ConferenceRow", entries) -> bool:
    """Add entered ``(kind, date)`` entries to the row's history columns."""
    by_kind: dict = {}
    for kind, when in parse_past_deadlines(entries):
        by_kind.setdefault(kind, []).append(when)
    changed = False
    for kind, dates in by_kind.items():
        column = f"{kind}_deadline_history"
        value = format_deadline_history([*parse_deadline_history(getattr(row, column)), *dates])
        if value != getattr(row, column):
            setattr(row, column, value)
            changed = True
    return changed


# --- Past editions ---------------------------------------------------------

# Two editions whose start dates are closer than this are the same edition.
SAME_EDITION_DAYS = 60


def _clean_location(value) -> Optional[str]:
    text = " ".join(str(value or "").replace("|", "/").split())
    return text or None


def parse_edition_history(value) -> List[tuple]:
    """The editions of a stored history value (or a list), most recent first.

    Each entry is ``(start, end, location)``; ``end`` and ``location`` may be
    None. ``value`` is the stored text (one ``START | END | LOCATION`` line
    each; ``;`` also separates entries), or a list of such tuples, of
    ``{"start", "end", "location"}`` objects (``start_date`` / ``end_date``
    accepted), or of lines. Editions starting within ``SAME_EDITION_DAYS`` of
    an earlier-listed one are the same edition: the earlier-listed entry wins,
    and its blanks are filled from the later one. Unreadable entries are skipped.
    """
    if value in (None, "", []):
        return []
    items = re.split(r"[;\n]", value) if isinstance(value, str) else list(value)
    merged: list = []
    for item in items:
        try:
            entry = _edition_entry(item)
        except ValueError:
            continue
        if entry is None:
            continue
        start, end, location = entry
        for i, (s, e, loc) in enumerate(merged):
            if abs((s - start).days) < SAME_EDITION_DAYS:
                merged[i] = (s, e or (end if s == start else None), loc or location)
                break
        else:
            merged.append(entry)
    return sorted(merged, key=lambda t: t[0], reverse=True)


def _edition_entry(item) -> "tuple | None":
    """One entered edition as ``(start, end, location)``; ValueError when unreadable."""
    if isinstance(item, dict):
        parts = [
            item.get("start") or item.get("start_date"),
            item.get("end") or item.get("end_date"),
            item.get("location"),
        ]
    elif isinstance(item, str):
        if not item.strip():
            return None
        parts = [p.strip() for p in item.split("|")]
        if len(parts) == 1:
            # "START [END] [LOCATION ...]" (the repeated flag, joined).
            words = item.split()
            parts = [words[0] if words else ""]
            rest = words[1:]
            if rest and re.fullmatch(r"\d{4}-\d{2}-\d{2}|-", rest[0]):
                parts.append(rest.pop(0))
            else:
                parts.append("")
            parts.append(" ".join(rest))
    else:
        parts = list(item)
    parts = (parts + [None, None])[:3]
    start = _coerce_date(parts[0] or None)
    if start is None:
        raise ValueError(f"past edition {item!r}: give a start date (YYYY-MM-DD).")
    end = None if parts[1] in (None, "", "-") else _coerce_date(parts[1])
    if end is not None and end < start:
        raise ValueError(f"past edition {item!r}: the end date is before the start date.")
    return start, end, _clean_location(parts[2])


def parse_past_editions(value) -> List[tuple]:
    """Parse entered past editions (see :func:`parse_edition_history`), strictly.

    Raises ``ValueError`` on an unreadable entry instead of skipping it.
    """
    if value in (None, "", []):
        return []
    items = re.split(r"[;\n]", value) if isinstance(value, str) else value
    if isinstance(items, dict):
        items = [items]
    for item in items:
        _edition_entry(item)
    return parse_edition_history(list(items))


def format_edition_history(entries) -> Optional[str]:
    """Stored form of a set of editions: one line each, most recent first."""
    lines = []
    for s, e, loc in parse_edition_history(entries):
        line = s.isoformat()
        if e or loc:
            line += f" | {e.isoformat()}" if e else " |"
        if loc:
            line += f" | {loc}"
        lines.append(line)
    return "\n".join(lines) or None


def _edition_ended(start, end, today: date) -> bool:
    return (end or start) < today


def past_editions(row, today: Optional[date] = None) -> List[tuple]:
    """Every known past edition as ``(start, end, location)``, most recent first.

    The stored history, the prior edition, and the upcoming edition once it has
    ended. The slots take precedence over a history entry for the same edition.
    ``row`` is an ORM row or a serialized row dict.
    """
    today = today or date.today()
    entries = []
    for edition in ("upcoming", "prior"):
        start = _value(row, f"{edition}_start_date")
        if start is None:
            continue
        end = _value(row, f"{edition}_end_date")
        if edition == "upcoming" and not _edition_ended(start, end, today):
            continue
        entries.append((start, end, _clean_location(_value(row, f"{edition}_location"))))
    entries += parse_edition_history(_value(row, "edition_history"))
    return parse_edition_history(entries)


def past_locations(row, today: Optional[date] = None) -> List[tuple]:
    """The past editions' locations as ``(first_year, last_year, location)``, newest first.

    Consecutive editions held in the same place (case and spacing ignored)
    are one entry, so "2021-2023: Chicago" covers the editions of 2021 through
    2023. An edition with no recorded location ends a run and is left out.
    """
    groups: list = []
    previous = None
    for start, _end, location in past_editions(row, today):
        if not location:
            previous = None
            continue
        key = location.casefold()
        if previous == key:
            last, _first, loc = groups[-1]
            groups[-1] = (last, start.year, loc)
        else:
            groups.append((start.year, start.year, location))
        previous = key
    return [(first, last, loc) for last, first, loc in groups]


def _add_past_editions(row: "ConferenceRow", entries) -> bool:
    """Add entered editions to the row's history (stored entries win on overlap).

    An edition held by a slot (within ``SAME_EDITION_DAYS`` of its start) is
    not added, since the slot already shows it.
    """
    slots = [
        getattr(row, f"{edition}_start_date")
        for edition in ("prior", "upcoming")
        if getattr(row, f"{edition}_start_date")
    ]
    new = [
        e for e in parse_past_editions(entries)
        if not any(abs((s - e[0]).days) < SAME_EDITION_DAYS for s in slots)
    ]
    if not new:
        return False
    value = format_edition_history([*parse_edition_history(row.edition_history), *new])
    if value == row.edition_history:
        return False
    row.edition_history = value
    return True


def _archive_editions(row: "ConferenceRow", before: dict, today: date) -> bool:
    """Add the editions a write moved out of the slots to ``edition_history``."""
    archived = []
    for edition in ("prior", "upcoming"):
        start = before.get(f"{edition}_start_date")
        if start is None or start >= today:
            continue
        if any(
            (s := getattr(row, f"{slot}_start_date")) is not None
            and abs((s - start).days) <= NEW_EDITION_GAP_DAYS
            for slot in ("prior", "upcoming")
        ):
            continue
        archived.append(
            (start, before.get(f"{edition}_end_date"), _clean_location(before.get(f"{edition}_location")))
        )
    if not archived:
        return False
    value = format_edition_history([*parse_edition_history(row.edition_history), *archived])
    if value == row.edition_history:
        return False
    row.edition_history = value
    return True


# --- Airports --------------------------------------------------------------


def displayed_location(row: "ConferenceRow") -> Optional[str]:
    """The location the table shows: the upcoming edition's, else the prior one's."""
    value = (row.upcoming_location or row.prior_location or "").strip()
    return value or None


def _sync_airports(row: "ConferenceRow") -> bool:
    """Clear the airports and venue flag when the displayed location changed.

    Returns whether anything was cleared. ``airports.refresh_airports`` then
    looks the new location up.
    """
    if row.airports_location == displayed_location(row):
        return False
    if row.airports is None and row.airports_location is None and row.location_venue is None:
        return False
    row.airports = row.airports_location = row.location_venue = None
    return True


# --- Conversion helpers ----------------------------------------------------

_DATE_FIELDS = (
    "prior_abstract_deadline",
    "prior_late_abstract_deadline",
    "prior_paper_deadline",
    "prior_decision_deadline",
    "prior_start_date",
    "prior_end_date",
    "upcoming_abstract_deadline",
    "upcoming_late_abstract_deadline",
    "upcoming_paper_deadline",
    "upcoming_decision_deadline",
    "upcoming_start_date",
    "upcoming_end_date",
)
# The six structured deadline-time columns (a time and a zone per deadline kind).
# ``deadline_time`` is derived from them, so it is not in this tuple.
_TIME_FIELDS = tuple(f"{k}_{part}" for k in KINDS for part in ("time", "timezone"))
# The free-text submission requirements (per series).
GUIDELINE_FIELDS = ("abstract_guidelines", "paper_guidelines")
REGISTRATION_COLUMNS = ("prior_registration", "upcoming_registration")
COST_COLUMNS = ("prior_cost", "upcoming_cost")


def cost_to_store(stored: Optional[str], new: Optional[str]) -> Optional[str]:
    """The cost text to write over ``stored``: the stored text when ``new``
    states the same fees in other words (:func:`models.same_cost`), unless
    ``new`` is in the tier format and the stored text is not (an upgrade);
    otherwise ``new``."""
    if stored and new and same_cost(stored, new) and (
        is_structured_cost(stored) or not is_structured_cost(new)
    ):
        return stored
    return new
# ``subcategory`` is the stored granular column; ``category`` is derived from it
# (written separately, like ``size``), so it is not in this round-trip tuple.
# ``prior_registration`` / ``upcoming_registration`` are free text (not dates), so
# they ride along with the other text fields here rather than in ``_DATE_FIELDS``.
# The free-text per-edition fields (registration, location, cost), each a
# prior/upcoming pair.
_EDITION_TEXT_FIELDS = tuple(
    f"{edition}_{suffix}"
    for suffix in ("registration", "location", "cost")
    for edition in ("prior", "upcoming")
)
_TEXT_FIELDS = (
    "name",
    "subcategory",
    "url",
    "attendance_source",
    "notes",
    "prior_registration",
    "upcoming_registration",
    "prior_location",
    "upcoming_location",
    "prior_cost",
    "upcoming_cost",
    *GUIDELINE_FIELDS,
    *_TIME_FIELDS,
)


def _derive_acceptance_rate(row: ConferenceRow) -> None:
    """Set the derived ``acceptance_rate`` from the row's acceptance lines."""
    latest = latest_acceptance(row.acceptance_rates)
    row.acceptance_rate = latest["rate"] if latest else None


def _row_to_model(row: ConferenceRow) -> Conference:
    """Build a :class:`Conference` from an ORM row."""
    data = {
        "acronym": row.acronym,
        "name": row.name,
        "subcategory": row.subcategory,
        "category": row.category,
        "format": row.format,
        "url": row.url,
        "notes": row.notes,
        "stable_location": bool(row.stable_location),
        "remote_option": RemoteOption(row.remote_option) if row.remote_option else None,
        "ccf_rank": row.ccf_rank,
        "core_rank": row.core_rank,
        "archival": row.archival,
        "attendance": row.attendance,
        "attendance_year": row.attendance_year,
        "attendance_source": row.attendance_source,
        "acceptance_rates": row.acceptance_rates,
    }
    for field in (*_DATE_FIELDS, *_EDITION_TEXT_FIELDS, *_TIME_FIELDS, *GUIDELINE_FIELDS):
        data[field] = getattr(row, field)
    return Conference(**data)


def _derived_months(row: ConferenceRow) -> tuple:
    """The row's four derived month values, in column order.

    Derives them through the :class:`Conference` model's ``*_month`` properties
    so the rule lives in exactly one place (each is the month of the upcoming
    date, falling back to the prior). Returns
    ``(conference, abstract, late_abstract, paper)``.
    """
    conf = _row_to_model(row)
    return (
        conf.conference_month,
        conf.abstract_month,
        conf.late_abstract_month,
        conf.paper_month,
    )


def _normalize_url(url: "str | None") -> "str | None":
    """Ensure a stored URL carries a scheme.

    Discovery sometimes returns bare domains (e.g. ``rsna.org/annual-meeting``).
    Without ``http(s)://`` the web table renders ``<a href>`` as a relative path,
    so the link 404s. Default a schemeless value to ``https://``.
    """
    if not url:
        return url
    if url.startswith(("http://", "https://")):
        return url
    return f"https://{url}"


def _apply_model_to_row(row: ConferenceRow, conf: Conference) -> None:
    """Copy all fields from a :class:`Conference` onto an ORM row."""
    row.acronym = conf.acronym
    row.stable_location = conf.stable_location
    for field in _TEXT_FIELDS:
        setattr(row, field, getattr(conf, field))
    for field in _DATE_FIELDS:
        setattr(row, field, getattr(conf, field))
    row.category = conf.category or None
    # The display text is derived from the structured times (and which deadline
    # dates exist), never taken as input -- so it always matches.
    row.deadline_time = conf.deadline_time
    row.url = _normalize_url(row.url)
    row.remote_option = conf.remote_option.value if conf.remote_option else None
    row.ccf_rank = conf.ccf_rank
    row.core_rank = conf.core_rank
    row.archival = conf.archival
    row.acceptance_rates = conf.acceptance_rates
    row.acceptance_rate = conf.acceptance_rate
    # Store the joined formats, collapsing an empty list to NULL so the presence
    # test (``format:*``) and search treat "no formats recorded" as unset.
    row.format = conf.format or None
    row.attendance = conf.attendance
    row.attendance_year = conf.attendance_year
    # Size is derived from attendance, never taken as input -- so it always matches.
    row.size = conf.size.value if conf.size else None
    # Month-of-year fields are derived from the dates, never taken as input (like
    # size) -- write them from the model's computed properties so the
    # stored columns always match the dates.
    row.conference_month = conf.conference_month
    row.abstract_month = conf.abstract_month
    row.late_abstract_month = conf.late_abstract_month
    row.paper_month = conf.paper_month


# --- Engine / helpers ------------------------------------------------------


# Engines are cached per URL so warm AWS Lambda invocations reuse the connection
# pool instead of rebuilding it (and re-running create_all) on every request.
_ENGINES: dict = {}


def _ensure_columns(engine: Engine) -> None:
    """Additively reconcile existing tables with the current ORM schema.

    ``create_all`` creates missing tables but never alters existing ones, so a
    database created before a new column was added (e.g. ``last_checked``) is
    left without it and every query referencing the column fails. For each mapped
    table that already exists, ``ALTER TABLE ADD COLUMN`` any column the live
    schema is missing.

    Scoped deliberately to additive, nullable columns: that is all the project's
    schema changes have needed so far, and it lets a long-lived SQLite file (or
    managed PostgreSQL instance) roll forward in place without a migration
    framework. A non-nullable, default-less column is skipped rather than added,
    since most backends reject adding one to a populated table.
    """
    inspector = sa_inspect(engine)
    with engine.begin() as conn:
        for table in Base.metadata.sorted_tables:
            if not inspector.has_table(table.name):
                continue  # create_all just made it; it already matches the model
            existing = {col["name"] for col in inspector.get_columns(table.name)}
            for column in table.columns:
                if column.name in existing:
                    continue
                if not column.nullable and column.default is None and column.server_default is None:
                    continue  # unsafe to add to existing rows; leave to a real migration
                ddl_type = column.type.compile(dialect=engine.dialect)
                conn.execute(
                    text(f'ALTER TABLE {table.name} ADD COLUMN {column.name} {ddl_type}')
                )


def _migrate_category_to_subcategory(engine: Engine) -> bool:
    """Rename a legacy ``category`` column to ``subcategory`` in place.

    The granular tag column was renamed ``category`` -> ``subcategory`` when the
    broad ``category`` was introduced. ``_ensure_columns`` only *adds*
    columns, so it cannot perform this rename; without it, a database created
    before the rename would have a ``category`` column (holding the granular tags)
    and no ``subcategory`` column, and every query would fail. Both SQLite (>=3.25)
    and PostgreSQL support ``ALTER TABLE ... RENAME COLUMN``.

    Idempotent: only renames when the table has the legacy ``category`` column and
    no ``subcategory`` column yet. Returns ``True`` when a rename was performed.
    """
    inspector = sa_inspect(engine)
    if not inspector.has_table(ConferenceRow.__tablename__):
        return False
    columns = {col["name"] for col in inspector.get_columns(ConferenceRow.__tablename__)}
    if "category" in columns and "subcategory" not in columns:
        with engine.begin() as conn:
            conn.execute(
                text(
                    f"ALTER TABLE {ConferenceRow.__tablename__} "
                    "RENAME COLUMN category TO subcategory"
                )
            )
        return True
    return False


def _migrate_registration_date_to_text(engine: Engine) -> None:
    """Rename the legacy registration *date* columns to free-text columns in place.

    Registration was reworked from a single date per edition to a free-text field
    (windows like "Early bird: ...; Regular: ..."), so ``*_registration_date``
    (Date) became ``*_registration`` (Text). ``_ensure_columns`` only *adds*
    columns, so without this a database created before the rework would keep the
    old date columns and lack the new text ones, and every query would fail.

    Idempotent: only renames a legacy column that is still present and whose new
    name does not yet exist. The columns were unused (registration was never
    populated), so on PostgreSQL the column type is additionally widened to text;
    SQLite's dynamic typing needs no type change.
    """
    inspector = sa_inspect(engine)
    if not inspector.has_table(ConferenceRow.__tablename__):
        return
    columns = {col["name"] for col in inspector.get_columns(ConferenceRow.__tablename__)}
    renames = (
        ("prior_registration_date", "prior_registration"),
        ("upcoming_registration_date", "upcoming_registration"),
    )
    table = ConferenceRow.__tablename__
    with engine.begin() as conn:
        for old, new in renames:
            if old in columns and new not in columns:
                conn.execute(
                    text(f"ALTER TABLE {table} RENAME COLUMN {old} TO {new}")
                )
                if engine.dialect.name != "sqlite":
                    conn.execute(
                        text(f"ALTER TABLE {table} ALTER COLUMN {new} TYPE text")
                    )


def _migrate_location_cost_to_editions(engine: Engine) -> None:
    """Move the legacy single ``location`` / ``cost`` columns into edition slots.

    Location and cost became per-edition pairs (``prior_*`` / ``upcoming_*``).
    The old value described the edition the table showed, so it moves to the
    upcoming slot when the row has any upcoming date and to the prior slot
    otherwise; the legacy column is then dropped. Runs after
    ``_ensure_columns`` has added the new columns. Idempotent: a no-op once the
    legacy columns are gone.
    """
    inspector = sa_inspect(engine)
    table = ConferenceRow.__tablename__
    if not inspector.has_table(table):
        return
    columns = {col["name"] for col in inspector.get_columns(table)}
    has_upcoming = " OR ".join(f"upcoming_{d} IS NOT NULL" for d in (
        "abstract_deadline", "late_abstract_deadline", "paper_deadline", "start_date", "end_date",
    ))
    with engine.begin() as conn:
        for legacy in ("location", "cost"):
            if legacy not in columns:
                continue
            empty = (
                f"{legacy} IS NOT NULL AND upcoming_{legacy} IS NULL "
                f"AND prior_{legacy} IS NULL"
            )
            conn.execute(text(
                f"UPDATE {table} SET upcoming_{legacy} = {legacy} "  # nosec B608
                f"WHERE {empty} AND ({has_upcoming})"
            ))
            conn.execute(text(
                f"UPDATE {table} SET prior_{legacy} = {legacy} WHERE {empty}"  # nosec B608
            ))
            conn.execute(text(f"ALTER TABLE {table} DROP COLUMN {legacy}"))


def _migrate_unknown_remote_to_null(engine: Engine) -> None:
    """Clear the retired ``remote_option`` value ``"unknown"`` to NULL in place.

    An unknown attendance option is now stored as no value rather than as its own
    enum member. Idempotent: a no-op once no row carries the old value.
    """
    if not sa_inspect(engine).has_table(ConferenceRow.__tablename__):
        return
    with engine.begin() as conn:
        conn.execute(
            text(
                f"UPDATE {ConferenceRow.__tablename__} SET remote_option = NULL "  # nosec B608
                "WHERE remote_option = 'unknown'"
            )
        )


def _migrate_ids_to_names(engine: Engine) -> int:
    """Re-key every row whose id is not the slug of its name; returns the count.

    Rows were once keyed by the upper-cased acronym. Each moved row records its
    former id in ``id_aliases``. Two rows whose names share a slug cannot both
    move, so that raises rather than merging them silently.
    """
    with Session(engine) as session:
        rows = list(session.scalars(select(ConferenceRow)))
        targets: dict[str, str] = {}
        for row in rows:
            new_id = name_id(row.name)
            if not new_id:
                raise RuntimeError(f"conference {row.id} has a name with no id: {row.name!r}")
            if new_id in targets:
                raise RuntimeError(
                    f"conferences {targets[new_id]} and {row.id} have the same name "
                    f"({row.name!r}); rename or delete one before opening the database"
                )
            targets[new_id] = row.id
        moves = [(row.id, name_id(row.name)) for row in rows if row.id != name_id(row.name)]
        if not moves:
            return 0
        table = ConferenceRow.__tablename__
        # Two passes through a temporary id, so a move onto an id another row is
        # leaving in the same migration cannot collide.
        for old_id, _ in moves:
            session.execute(
                text(f"UPDATE {table} SET id = :tmp WHERE id = :old"),  # nosec B608
                {"tmp": f"~migrating~{old_id}", "old": old_id},
            )
        for old_id, new_id in moves:
            session.execute(
                text(f"UPDATE {table} SET id = :new WHERE id = :tmp"),  # nosec B608
                {"new": new_id, "tmp": f"~migrating~{old_id}"},
            )
            session.merge(IdAliasRow(old_id=old_id, new_id=new_id))
        session.commit()
    return len(moves)


def get_engine(db_url: str = DEFAULT_DATABASE_URL) -> Engine:
    """Return a cached SQLAlchemy engine for ``db_url``, ensuring tables exist.

    ``pool_pre_ping`` recycles stale connections, which matters when a managed
    PostgreSQL instance sits behind Lambda and may drop idle connections.
    """
    engine = _ENGINES.get(db_url)
    if engine is None:
        kwargs = {"future": True, "pool_pre_ping": True}
        if db_url.startswith("postgresql"):
            # Lambda handles one request at a time per container, so keep the
            # pool tiny; overflow covers brief concurrency.
            kwargs.update(pool_size=1, max_overflow=2)
        engine = create_engine(db_url, **kwargs)
        Base.metadata.create_all(engine)
        # Rename the legacy granular column before the additive reconcile adds the
        # new ``category`` column alongside it.
        _migrate_category_to_subcategory(engine)
        # Rename the legacy registration *date* columns to the new free-text
        # columns before the additive reconcile, so it sees them already present.
        _migrate_registration_date_to_text(engine)
        # Detect a pre-existing table missing the stored month columns *before* the
        # additive reconcile adds them, so we know to backfill them afterward (a
        # fresh table is created by ``create_all`` already carrying them).
        inspector = sa_inspect(engine)
        # Any missing month column means the backfill is needed: a database
        # created before ``late_abstract_month`` was added has the other three but
        # not it, and ``_ensure_columns`` adds columns empty.
        months_missing = inspector.has_table(ConferenceRow.__tablename__) and not (
            _MONTH_COLUMNS
            <= {c["name"] for c in inspector.get_columns(ConferenceRow.__tablename__)}
        )
        # Likewise detect a database predating the structured deadline-time
        # columns, whose free-text ``deadline_time`` must be parsed into them.
        times_missing = inspector.has_table(ConferenceRow.__tablename__) and not (
            set(_TIME_FIELDS)
            <= {c["name"] for c in inspector.get_columns(ConferenceRow.__tablename__)}
        )
        _ensure_columns(engine)
        _migrate_location_cost_to_editions(engine)
        _migrate_unknown_remote_to_null(engine)
        # Move rows keyed by the legacy acronym id onto their name id.
        _migrate_ids_to_names(engine)
        # Cache before any backfill helper, which calls get_engine reentrantly.
        _ENGINES[db_url] = engine
        if times_missing:
            # Parse the legacy free-text deadline times into the new columns.
            backfill_deadline_times(db_url)
        if months_missing:
            # The freshly added month columns are empty; derive them from the
            # existing dates so they match what the table shows immediately.
            recompute_months(db_url)
    return engine


# The published venue-ranking columns. Discovery never researches them, so a
# discovery write keeps the stored values (``upsert_conferences``).
RANK_FIELDS = ("ccf_rank", "core_rank")
_RANK_NORMALIZERS = {"ccf_rank": normalize_ccf_rank, "core_rank": normalize_core_rank}


# Stored columns that can be pinned: every researched input. Derived columns
# (size, months, deadline_time) follow their pinned inputs.
PINNABLE_FIELDS = (
    "acronym", "subcategory", "category", "format", "url", "remote_option",
    *RANK_FIELDS, "archival", "stable_location", "attendance", "attendance_year", "attendance_source", "notes",
    *_DATE_FIELDS, *_EDITION_TEXT_FIELDS, *_TIME_FIELDS, *GUIDELINE_FIELDS,
)


def pinned_fields(row: ConferenceRow) -> List[str]:
    """The row's pinned columns, in :data:`PINNABLE_FIELDS` order."""
    names = {n.strip() for n in (row.pinned or "").split(",")}
    return [f for f in PINNABLE_FIELDS if f in names]


def _pin_snapshot(row: ConferenceRow) -> dict:
    """The current values of the row's pinned columns."""
    return {f: getattr(row, f) for f in pinned_fields(row)}


def _restore_pins(row: ConferenceRow, snapshot: dict) -> bool:
    """Put pinned values back after a discovery write and re-derive the columns
    computed from them. Returns whether anything was restored."""
    changed = [f for f, v in snapshot.items() if getattr(row, f) != v]
    for field in changed:
        setattr(row, field, snapshot[field])
    if changed:
        name = row.name
        _apply_model_to_row(row, _row_to_model(row))
        row.name = name
    return bool(changed)


def set_pins(
    row_id: str,
    pin: Iterable[str] = (),
    unpin: Iterable[str] = (),
    db_url: str = DEFAULT_DATABASE_URL,
) -> List[str]:
    """Pin and/or unpin stored columns of one series; returns its pinned columns.

    Raises ``ValueError`` for an unknown id or a column not in
    :data:`PINNABLE_FIELDS`.
    """
    pin, unpin = set(pin), set(unpin)
    unknown = (pin | unpin) - set(PINNABLE_FIELDS)
    if unknown:
        raise ValueError(f"cannot pin: {', '.join(sorted(unknown))}")
    engine = get_engine(db_url)
    with Session(engine) as session:
        row = session.get(ConferenceRow, row_id)
        if row is None:
            raise ValueError(f"no conference with id {row_id}")
        current = (set(pinned_fields(row)) | pin) - unpin
        row.pinned = ", ".join(f for f in PINNABLE_FIELDS if f in current) or None
        session.commit()
        return pinned_fields(row)


def upsert_conferences(
    conferences: Iterable[Conference],
    db_url: str = DEFAULT_DATABASE_URL,
    manual: bool = False,
) -> int:
    """Insert or update conference rows, keyed on :attr:`Conference.id`.

    Idempotent: re-running discovery updates existing rows rather than
    duplicating them. Returns the number of rows written.

    This is the discovery write path: a series' pinned columns keep their
    values, and a run that reports no category, archival answer, or
    stable-location flag keeps the stored one. ``manual=True`` (``add --update --overwrite``) replaces the
    whole row as given instead.
    """
    engine = get_engine(db_url)
    written = 0
    with Session(engine) as session:
        for conf in conferences:
            row = match_row(session, conf.name, conf.acronym, conf.subcategories)
            if row is None:
                row = ConferenceRow(id=conf.id, name=conf.name)
                session.add(row)
            # The stored name is the index: a run that reports it under another
            # spelling updates the row but never renames it (see ``match_row``).
            name = row.name
            stable = bool(row.stable_location)
            category = row.category
            ranks = {f: getattr(row, f) for f in RANK_FIELDS}
            archival = row.archival
            acceptance = row.acceptance_rates
            guidelines = {f: getattr(row, f) for f in GUIDELINE_FIELDS}
            registration = {f: getattr(row, f) for f in REGISTRATION_COLUMNS}
            costs = {
                edition: (getattr(row, f"{edition}_cost"), getattr(row, f"{edition}_start_date"))
                for edition in ("prior", "upcoming")
            }
            pins = {} if manual else _pin_snapshot(row)
            before = _extension_snapshot(row)
            history_before = _history_snapshot(row)
            _apply_model_to_row(row, conf)
            row.name = name
            if not manual:
                # A run that reports no category keeps the stored one.
                if not conf.categories:
                    row.category = category
                # Discovery does not research the venue rankings, so one it
                # does not report keeps the stored value.
                for field, value in ranks.items():
                    if getattr(conf, field) is None:
                        setattr(row, field, value)
                # A run that does not report whether the series is archival
                # (unknown) keeps the stored answer.
                if conf.archival is None:
                    row.archival = archival
                # Nor the acceptance rates (a published list fills them).
                if conf.acceptance_rates is None:
                    row.acceptance_rates = acceptance
                    _derive_acceptance_rate(row)
                # The survey does not research guidelines (a dedicated pass
                # does), so one it does not report keeps the stored text.
                for field, value in guidelines.items():
                    if getattr(conf, field) is None:
                        setattr(row, field, value)
                # Registration has its own pass too, so a survey that reports
                # none keeps the stored text.
                for field, value in registration.items():
                    if getattr(conf, field) is None:
                        setattr(row, field, value)
                # Cost: sources reword the same fees from run to run, so a value
                # with the same amounts keeps the stored text, and a run that
                # reports none for the same edition keeps the stored one.
                for edition, (stored, start) in costs.items():
                    column = f"{edition}_cost"
                    if getattr(row, column) is None and getattr(row, f"{edition}_start_date") == start:
                        setattr(row, column, stored)
                    else:
                        setattr(row, column, cost_to_store(stored, getattr(row, column)))
                # A stable-location flag is usually set by hand; a run that does
                # not report one keeps it (clear it with ``add --update``).
                row.stable_location = conf.stable_location or stable
                _restore_pins(row, pins)
            _record_extensions(row, before)
            _archive_deadlines(row, history_before)
            _sync_airports(row)
            session.flush()
            written += 1
        session.commit()
    return written


def _coerce_date(value):
    """Parse an ISO date string (or pass through a date/None) for merge ingest."""
    from datetime import date as _date

    if value is None or isinstance(value, _date):
        return value
    text = str(value).strip()
    if not text:
        return None
    return _date.fromisoformat(text)


def _coerce_bool(value) -> Optional[bool]:
    """Parse a flag from a record (bool, or yes/no/true/false text); None if unset."""
    if value is None or isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("true", "yes", "y", "1"):
        return True
    if text in ("false", "no", "n", "0"):
        return False
    return None


# Fields a researched record may carry. Date fields are parsed from ISO strings;
# the enum-backed fields are validated against their controlled vocabularies.
# ``subcategory`` is handled separately (it may arrive as a list or a delimited
# string and is normalized to the comma-joined form), as is ``category``, so
# neither is in this tuple.
_MERGEABLE_TEXT_FIELDS = (
    "name",
    "url",
    "attendance_source",
    "notes",
    "prior_registration",
    "upcoming_registration",
    "prior_location",
    "upcoming_location",
    "prior_cost",
    "upcoming_cost",
    *GUIDELINE_FIELDS,
)
# Legacy single-value keys (older exports and researched records) and the
# edition slot they fill.
_LEGACY_EDITION_KEYS = {"location": "upcoming_location", "cost": "upcoming_cost"}

# Integer fields a researched record may carry. Parsed from int/numeric strings;
# invalid values are silently ignored. ``size`` is not mergeable -- it is derived
# from ``attendance`` after the merge (see ``merge_records``).
_MERGEABLE_INT_FIELDS = ("attendance", "attendance_year")


def _record_subcategory(record: dict):
    """The granular tag value from a record, checking the accepted keys in order.

    Accepts ``subcategory`` or ``subcategories``. Returns the raw value (list or
    string), or ``None`` when none is present.
    """
    for key in ("subcategory", "subcategories"):
        value = record.get(key)
        if value not in (None, "", []):
            return value
    return None


def _dated_kinds(row: "ConferenceRow") -> List[str]:
    """The deadline kinds a row has any date for (prior or upcoming)."""
    return [
        k
        for k in KINDS
        if getattr(row, f"upcoming_{k}_deadline") or getattr(row, f"prior_{k}_deadline")
    ]


def merge_records(
    records: Iterable[dict],
    db_url: str = DEFAULT_DATABASE_URL,
) -> int:
    """Merge partial researched records into existing rows without clobbering.

    Each record names its row by ``id`` (exactly, or a former id via
    ``id_aliases``) or else by ``name`` / ``acronym`` (see :func:`match_row`). Only
    keys that are present *and* non-null/non-empty overwrite the stored value, so
    a record that carries just newly found dates leaves the row's name, url,
    subcategory, and attendance untouched. This is the offline counterpart to
    discovery: research gathered by any means (e.g. an interactive agent's web
    search) can be folded into the table without calling the Anthropic API.

    Date fields accept ISO ``YYYY-MM-DD`` strings; ``remote_option`` is validated
    against its enum and silently ignored if invalid; ``attendance`` /
    ``attendance_year`` are parsed as integers. The ``size`` bucket is never
    taken from a record -- it is recomputed from ``attendance`` after merging, so
    it cannot disagree with the figure. The granular tag arrives under
    ``subcategory`` / ``subcategories`` and the broad one under ``category`` /
    ``categories``. A record that matches no
    existing row is inserted (under the id of its name) only when it supplies a
    ``name`` (otherwise skipped). An existing row's name is never changed here -- it is the index;
    see :func:`rename_conference`. Returns the number of rows written.
    """
    engine = get_engine(db_url)
    written = 0
    with Session(engine) as session:
        for record in records:
            explicit_id = str(record.get("id") or "").strip()
            name = " ".join(str(record.get("name") or "").split())
            acronym = str(record.get("acronym") or "").strip()
            if explicit_id:
                row = resolve_row(session, explicit_id)
            elif name:
                row = match_row(
                    session, name, acronym,
                    normalize_subcategories(_record_subcategory(record) or ""),
                )
            else:
                continue
            if row is None:
                if not (name and name_id(name)):
                    continue
                # A new series may arrive with only a name; the tag column is NOT NULL.
                row = ConferenceRow(
                    id=name_id(name), acronym=acronym or name, name=name, subcategory="",
                )
                session.add(row)

            changed = False
            before = _extension_snapshot(row)
            history_before = _history_snapshot(row)
            for field in _DATE_FIELDS:
                if field in record and record[field] not in (None, ""):
                    setattr(row, field, _coerce_date(record[field]))
                    changed = True
            if _record_extensions(row, before):
                changed = True
            # Extension history entered by hand (`add`, the website form).
            if _add_extensions(row, record.get("deadline_extensions")):
                changed = True
            # Deadlines of an edition the new dates replaced, and past deadlines
            # entered by hand (`add`, the website form); the CSV export's
            # history columns re-import the same way.
            if _archive_deadlines(row, history_before):
                changed = True
            if _add_past_deadlines(row, record.get("past_deadlines")):
                changed = True
            for kind in HISTORY_KINDS:
                column = f"{kind}_deadline_history"
                if record.get(column) not in (None, "", []) and _add_past_deadlines(
                    row, [(kind, d) for d in parse_deadline_history(record[column])]
                ):
                    changed = True
            # Past editions entered by hand, or the exported history column.
            for key in ("past_editions", "edition_history"):
                if record.get(key) not in (None, "", []) and _add_past_editions(row, record[key]):
                    changed = True
            for field in _MERGEABLE_TEXT_FIELDS:
                if field == "name":
                    continue  # the index; set on insert above, never merged
                value = record.get(field)
                if value in (None, ""):
                    legacy_key = next(
                        (k for k, f in _LEGACY_EDITION_KEYS.items() if f == field), None
                    )
                    value = record.get(legacy_key) if legacy_key else None
                if field in GUIDELINE_FIELDS:
                    value = normalize_guidelines(value)
                if field in REGISTRATION_COLUMNS:
                    value = normalize_registration(value)
                if field in COST_COLUMNS:
                    value = normalize_cost(value)
                    if value is not None:
                        value = cost_to_store(getattr(row, field), value)
                        if value == getattr(row, field):
                            continue
                if value not in (None, ""):
                    setattr(row, field, str(value).strip())
                    changed = True
            # stable_location is a flag, so an explicit false is a value (it
            # clears the flag); only a missing or blank one leaves it alone.
            stable = _coerce_bool(record.get("stable_location"))
            if stable is not None and bool(row.stable_location) != stable:
                row.stable_location = stable
                changed = True
            # Archival is yes / no; an explicit no is a value, and a missing,
            # blank, or unreadable one leaves the stored answer alone.
            try:
                archival = normalize_archival(record.get("archival"))
            except ValueError:
                archival = None
            if archival is not None and row.archival != archival:
                row.archival = archival
                changed = True
            for field in _MERGEABLE_INT_FIELDS:
                value = record.get(field)
                if value not in (None, ""):
                    try:
                        setattr(row, field, int(str(value).strip()))
                        changed = True
                    except ValueError:
                        pass
            # Deadline times: six structured fields (a time and a zone per kind),
            # normalized to 24-hour HH:MM and canonical zone codes; an unreadable
            # value is ignored. The legacy free-text ``deadline_time`` is still
            # accepted (older exports) and fills whichever structured fields the
            # record did not set itself.
            time_values = {f: record.get(f) for f in _TIME_FIELDS}
            legacy = record.get("deadline_time")
            if legacy not in (None, ""):
                dated = _dated_kinds(row)
                for key, value in parse_legacy_deadline_time(str(legacy), dated).items():
                    if time_values.get(key) in (None, ""):
                        time_values[key] = value
            for field, value in time_values.items():
                if value in (None, ""):
                    continue
                norm = (normalize_time if field.endswith("_time") else normalize_timezone)(value)
                if norm and getattr(row, field) != norm:
                    setattr(row, field, norm)
                    changed = True
            # Subcategory may be a list or a delimited string; store the
            # normalized, comma-joined form so multi-tag records merge cleanly.
            subcategory = _record_subcategory(record)
            if subcategory is not None:
                subs = normalize_subcategories(subcategory)
                if subs:
                    row.subcategory = ", ".join(subs)
                    changed = True
            category = record.get("category")
            if category in (None, "", []):
                category = record.get("categories")
            if category not in (None, "", []):
                joined = ", ".join(normalize_categories(category))
                if joined and row.category != joined:
                    row.category = joined
                    changed = True
            # Formats (abstract/paper/poster/oral): a list or a delimited string,
            # normalized to the canonical-ordered, comma-joined form. Accepts the
            # singular ``format`` key or the plural ``formats``. Only a non-empty
            # normalized value overwrites, so a partial record never clears it.
            fmt_value = record.get("format")
            if fmt_value in (None, "", []):
                fmt_value = record.get("formats")
            if fmt_value not in (None, "", []):
                fmts = normalize_formats(fmt_value)
                joined = ", ".join(fmts)
                if joined and row.format != joined:
                    row.format = joined
                    changed = True
            # Airports belong to the displayed location: a changed location
            # clears them, and the next lookup re-runs.
            if _sync_airports(row):
                changed = True
            # Venue rankings: only a valid, non-blank value overwrites (an
            # invalid one is rejected by ``add`` before it gets here).
            for field, normalize in _RANK_NORMALIZERS.items():
                raw = record.get(field)
                if raw in (None, ""):
                    raw = record.get(field.removesuffix("_rank"))
                if raw in (None, ""):
                    continue
                try:
                    rank = normalize(raw)
                except ValueError:
                    continue
                if rank and getattr(row, field) != rank:
                    setattr(row, field, rank)
                    changed = True
            # Acceptance rates: entered years replace the stored ones for the
            # same year; other stored years are kept. An unreadable value is
            # rejected by ``add`` before it gets here.
            accept = record.get("acceptance_rates")
            if accept in (None, "", []):
                accept = record.get("acceptance")
            if accept not in (None, "", []):
                try:
                    merged = merge_acceptance_rates(row.acceptance_rates, accept)
                except ValueError:
                    merged = row.acceptance_rates
                if merged != row.acceptance_rates:
                    row.acceptance_rates = merged
                    _derive_acceptance_rate(row)
                    changed = True
            remote = record.get("remote_option")
            if remote not in (None, ""):
                try:
                    row.remote_option = RemoteOption(str(remote).strip().lower()).value
                    changed = True
                except ValueError:
                    pass
            # Size is always derived from the (possibly just-merged) attendance,
            # never taken from the record, so the stored bucket can't disagree with
            # the figure. Recompute it whenever it would change.
            size = size_for_attendance(row.attendance)
            size_value = size.value if size else None
            if size_value != row.size:
                row.size = size_value
                changed = True
            # The month columns are derived from the (possibly just-merged) dates,
            # never taken from the record -- so, like size above, they
            # are re-derived here rather than left carrying the month of a date the
            # merge has since replaced.
            # The display text is derived from the structured times and the dates,
            # so re-derive it after both may have changed.
            deadline_text = _row_to_model(row).deadline_time
            if deadline_text != row.deadline_time:
                row.deadline_time = deadline_text
                changed = True
            months = _derived_months(row)
            if months != (
                row.conference_month,
                row.abstract_month,
                row.late_abstract_month,
                row.paper_month,
            ):
                (
                    row.conference_month,
                    row.abstract_month,
                    row.late_abstract_month,
                    row.paper_month,
                ) = months
                changed = True
            # Flush so a later record in the batch can match this row.
            session.flush()
            if changed:
                written += 1
        session.commit()
    return written


_EDITION_SUFFIXES = EDITION_SUFFIXES
# Two start dates further apart than this belong to different editions.
NEW_EDITION_GAP_DAYS = 180


def _shift_to_prior(row: ConferenceRow) -> None:
    """Move the upcoming edition into the prior slots and clear the upcoming ones.

    A series with a stable location keeps its prior location when the moving
    edition has none recorded, since the place is the same either way.
    """
    kept = row.prior_location if row.stable_location else None
    for suffix in _EDITION_SUFFIXES:
        setattr(row, f"prior_{suffix}", getattr(row, f"upcoming_{suffix}"))
        setattr(row, f"upcoming_{suffix}", None)
    if not row.prior_location:
        row.prior_location = kept


def _roll_editions(row: ConferenceRow, conf: Conference) -> None:
    """Realign a row's edition slots with a refreshed record before merging.

    A fill-only merge cannot clear a field, so when a refresh reports a new
    edition, fields of the old edition that the new record leaves blank would
    otherwise survive under the wrong edition. When the refreshed upcoming
    edition starts well after the stored one, the stored upcoming edition has
    become the prior one: shift it into the prior slots and clear the upcoming
    slots. When the refreshed prior edition is a different edition from the
    stored prior one, clear the stored prior slots.
    """
    old_up, new_up = row.upcoming_start_date, conf.upcoming_start_date
    if old_up and new_up and (new_up - old_up).days > NEW_EDITION_GAP_DAYS:
        _shift_to_prior(row)
    old_prior, new_prior = row.prior_start_date, conf.prior_start_date
    if old_prior and new_prior and abs((new_prior - old_prior).days) > NEW_EDITION_GAP_DAYS:
        for suffix in _EDITION_SUFFIXES:
            if suffix == "location" and row.stable_location:
                continue  # the same place every edition
            setattr(row, f"prior_{suffix}", None)


def apply_edition_fields(
    row: ConferenceRow,
    fields: dict,
    today: Optional[date] = None,
    new_edition: bool = False,
) -> List[str]:
    """Write structured values from an authoritative source onto ``row``.

    The write path for the OpenReview sync (``openreview_source``): ``fields``
    maps stored column names to values (edition dates, the per-series time
    columns, a location). ``new_edition`` first moves the stored upcoming
    edition into the prior slots (it is skipped, and nothing is written, when
    an upcoming column is pinned). Pinned columns are left as they are; the
    derived columns (months, ``deadline_time``) are re-derived, and extensions,
    the deadline history, and the airports are maintained as in the other
    write paths. Returns the columns that changed. The caller commits.
    """
    today = today or date.today()
    pinned = set(pinned_fields(row))
    before = _extension_snapshot(row)
    history_before = _history_snapshot(row)
    changed = []
    if new_edition:
        if any(f.startswith("upcoming_") for f in pinned):
            return []
        _shift_to_prior(row)
        changed.append("edition")
    for column, value in fields.items():
        if column in pinned or getattr(row, column) == value:
            continue
        setattr(row, column, value)
        changed.append(column)
    if changed:
        name = row.name
        _apply_model_to_row(row, _row_to_model(row))
        row.name = name
        _record_extensions(row, before, today)
        _archive_deadlines(row, history_before, today)
        _sync_airports(row)
    return changed


def _conference_to_record(conf: Conference) -> dict:
    """A :class:`Conference` as a :func:`merge_records` record (blank fields omitted)."""
    record: dict = {"id": conf.id, "acronym": conf.acronym, "name": conf.name}
    for field in (*_DATE_FIELDS, *_MERGEABLE_TEXT_FIELDS, *_MERGEABLE_INT_FIELDS, *_TIME_FIELDS):
        value = getattr(conf, field)
        if value not in (None, ""):
            record[field] = value
    if conf.subcategories:
        record["subcategories"] = conf.subcategories
    if conf.categories:
        record["categories"] = conf.categories
    if conf.formats:
        record["formats"] = conf.formats
    if conf.remote_option is not None:
        record["remote_option"] = conf.remote_option.value
    # Archival is carried when known (yes or no); unknown keeps the stored value.
    if conf.archival is not None:
        record["archival"] = conf.archival
    # Only a positive flag is carried: a refresh that does not mention it must
    # not clear one set by hand.
    if conf.stable_location:
        record["stable_location"] = True
    return record


def apply_refreshed_conferences(
    conferences: Iterable[Conference], db_url: str = DEFAULT_DATABASE_URL
) -> int:
    """Fold a targeted refresh into *existing* rows without losing data.

    A targeted re-check (``discover.refresh_conferences``) researches a handful
    of named series and may not re-find every field (attendance, cost, ...), so
    unlike :func:`upsert_conferences` it must not overwrite a stored value with a
    blank. Each record is merged fill-only via :func:`merge_records`, after
    :func:`_roll_editions` realigns the edition slots when the refresh reports a
    new edition. Records for series not already in the table are skipped.
    A series' pinned columns are left as they are. Returns the number of rows
    written.
    """
    conferences = list(conferences)
    engine = get_engine(db_url)
    records = []
    with Session(engine) as session:
        for conf in conferences:
            row = match_row(session, conf.name, conf.acronym, conf.subcategories)
            if row is None:
                continue
            pins = _pin_snapshot(row)
            history_before = _history_snapshot(row)
            _roll_editions(row, conf)
            _restore_pins(row, pins)
            _archive_deadlines(row, history_before)
            record = _conference_to_record(conf)
            # The record's keys for the pinned columns (the tag lists travel
            # under their plural names).
            for field in pins:
                record.pop(field, None)
                record.pop({"subcategory": "subcategories", "category": "categories",
                            "format": "formats"}.get(field, field), None)
            record["id"] = row.id
            records.append(record)
        session.commit()
    return merge_records(records, db_url=db_url)


def roll_past_editions(
    db_url: str = DEFAULT_DATABASE_URL, today: Optional[date] = None
) -> dict:
    """Move finished upcoming editions into the prior slots, by date alone.

    :func:`_roll_editions` only rolls when a refresh reports a new edition, so a
    meeting that has ended stays in the upcoming slots until the next one is
    announced. This pass needs no agent. Two repairs, in order:

    - **duplicate**: the prior and upcoming slots hold the same edition (equal
      start dates). The prior slots fill any upcoming blanks and are cleared,
      as :class:`Conference` does for new records.
    - **rolled**: the upcoming meeting is over (its end date, or its start date
      when no end is known, is before ``today``) and no upcoming deadline is
      still ahead. The upcoming edition replaces the prior one, and the upcoming
      slots are cleared. The replaced prior edition's deadlines move to the
      deadline history columns (``_archive_deadlines``).

    The table, the derived months, and the deadline-time text all read
    "upcoming, falling back to prior", so a roll does not change what they show.
    Returns ``{"duplicate": [ids], "rolled": [ids]}``.
    """
    today = today or date.today()
    out: dict = {"duplicate": [], "rolled": []}
    engine = get_engine(db_url)
    with Session(engine) as session:
        for row in session.scalars(select(ConferenceRow)):
            for kind in KINDS:
                column = f"{kind}_deadline_extension"
                pruned = _prune_extensions(getattr(row, column), today)
                if pruned != getattr(row, column):
                    setattr(row, column, pruned)
            # The rolled-out prior edition's deadlines move to the history.
            history_before = _history_snapshot(row)
            if row.prior_start_date and row.prior_start_date == row.upcoming_start_date:
                for suffix in _EDITION_SUFFIXES:
                    if getattr(row, f"upcoming_{suffix}") in (None, ""):
                        setattr(row, f"upcoming_{suffix}", getattr(row, f"prior_{suffix}"))
                    setattr(row, f"prior_{suffix}", None)
                out["duplicate"].append(row.id)
            end = row.upcoming_end_date or row.upcoming_start_date
            deadlines = (
                row.upcoming_abstract_deadline,
                row.upcoming_late_abstract_deadline,
                row.upcoming_paper_deadline,
            )
            if not (
                end is None
                or end >= today
                or any(d is not None and d >= today for d in deadlines)
            ):
                _shift_to_prior(row)
                out["rolled"].append(row.id)
            _archive_deadlines(row, history_before, today)
        for row in session.scalars(select(ConferenceRow)):
            _sync_airports(row)
        session.commit()
    return out


def distinct_subcategories(db_url: str = DEFAULT_DATABASE_URL) -> set[str]:
    """Return the set of subcategory tags currently present in the table.

    Tags are normalized (lowercased, split on ``,``/``;``) the same way the model
    stores them, so callers can compare a candidate tag against the table's
    existing vocabulary -- e.g. to warn when a manual ``add`` introduces a tag no
    other row uses.
    """
    engine = get_engine(db_url)
    subs: set[str] = set()
    with Session(engine) as session:
        for joined in session.scalars(select(ConferenceRow.subcategory)):
            subs.update(normalize_subcategories(joined))
    return subs


def distinct_categories(db_url: str = DEFAULT_DATABASE_URL) -> List[str]:
    """The category tags currently present in the table, the suggested
    ``models.CATEGORIES`` first in canonical order, then any custom ones sorted."""
    engine = get_engine(db_url)
    tags: set[str] = set()
    with Session(engine) as session:
        for joined in session.scalars(select(ConferenceRow.category)):
            tags.update(normalize_categories(joined))
    return normalize_categories(sorted(tags))


def discovery_subcategories(db_url: str = DEFAULT_DATABASE_URL) -> list[str]:
    """Every field a whole-table discovery run surveys: the subcategories in
    the table, sorted."""
    return sorted(distinct_subcategories(db_url))


def recompute_sizes(db_url: str = DEFAULT_DATABASE_URL) -> int:
    """Re-derive every row's stored ``size`` from its ``attendance``.

    ``size`` is denormalized (stored so the search/sort can use it as a column) but
    only ever written from :func:`models.size_for_attendance` on insert/merge. If
    the size *thresholds* change, already-stored rows keep their old bucket until
    rewritten -- this re-derives them all in place. Idempotent. Returns the number
    of rows whose stored size changed.
    """
    engine = get_engine(db_url)
    changed = 0
    with Session(engine) as session:
        for row in session.scalars(select(ConferenceRow)):
            size = size_for_attendance(row.attendance)
            value = size.value if size else None
            if value != row.size:
                row.size = value
                changed += 1
        session.commit()
    return changed


def recompute_months(db_url: str = DEFAULT_DATABASE_URL) -> int:
    """Re-derive every row's stored month fields from its dates.

    ``conference_month`` / ``abstract_month`` / ``paper_month`` are denormalized
    (stored so the search/sort can use them as columns) but only ever written from
    the ``Conference`` model's ``*_month`` properties on insert/merge -- each is the
    month of the upcoming date, falling back to the prior one. This re-derives them
    all in place (e.g. to backfill rows stored before the columns existed, or after
    an out-of-band date edit). Idempotent. Returns the number of rows whose stored
    months changed.
    """
    engine = get_engine(db_url)
    changed = 0
    with Session(engine) as session:
        for row in session.scalars(select(ConferenceRow)):
            new = _derived_months(row)
            current = (
                row.conference_month,
                row.abstract_month,
                row.late_abstract_month,
                row.paper_month,
            )
            if new != current:
                (
                    row.conference_month,
                    row.abstract_month,
                    row.late_abstract_month,
                    row.paper_month,
                ) = new
                changed += 1
        session.commit()
    return changed


def backfill_deadline_times(db_url: str = DEFAULT_DATABASE_URL) -> int:
    """Parse legacy free-text ``deadline_time`` into the structured columns.

    One-time migration, run when a database predating the six time/zone columns is
    first opened. Only rows with a stored ``deadline_time`` and no structured value
    yet are touched, so it is idempotent and never overwrites a structured value.
    An unlabeled time is assigned to each deadline kind the row has a date for. A
    text that parses to nothing (e.g. a bare "EOD") is left as it was. The display
    text is then re-derived, which also normalizes it ("11:59 PM EST" ->
    "11:59 PM ET"). Returns the number of rows converted.
    """
    engine = get_engine(db_url)
    converted = 0
    with Session(engine) as session:
        for row in session.scalars(select(ConferenceRow)):
            if not row.deadline_time or any(getattr(row, f) for f in _TIME_FIELDS):
                continue
            parsed = parse_legacy_deadline_time(row.deadline_time, _dated_kinds(row))
            if not parsed:
                continue
            for field, value in parsed.items():
                setattr(row, field, value)
            row.deadline_time = _row_to_model(row).deadline_time
            converted += 1
        session.commit()
    return converted


def recompute_deadline_times(db_url: str = DEFAULT_DATABASE_URL) -> int:
    """Re-derive every row's stored ``deadline_time`` text from its structured times.

    The text depends on the six time/zone columns and on which deadline dates the
    row has, so an out-of-band edit to either leaves it stale until rewritten.
    Idempotent. Returns the number of rows whose stored text changed.
    """
    engine = get_engine(db_url)
    changed = 0
    with Session(engine) as session:
        for row in session.scalars(select(ConferenceRow)):
            text_now = _row_to_model(row).deadline_time
            if text_now != row.deadline_time:
                row.deadline_time = text_now
                changed += 1
        session.commit()
    return changed


def attendance_hint_key(conf: Conference) -> str:
    """The key :func:`known_attendance_sources` files a series' hint under."""
    return f"{conf.acronym} — {conf.name}" if conf.acronym != conf.name else conf.name


def attendance_hints_for(targets: Iterable[Conference], hints: dict) -> dict:
    """The entries of *hints* (from :func:`known_attendance_sources`) for *targets*."""
    keys = {attendance_hint_key(t) for t in targets}
    return {k: v for k, v in hints.items() if k in keys}


def known_attendance_sources(
    db_url: str = DEFAULT_DATABASE_URL,
    subcategories: "Optional[Iterable[str]]" = None,
) -> dict:
    """Map ``"ACRONYM — Name"`` -> ``{"source": url, "year": int|None}`` for rows that carry a
    stored attendance source, optionally restricted to the given subcategories.

    Discovery feeds this back into the research prompt on a refresh so the model
    re-checks the URL a figure last came from (and, when the URL is year-stamped,
    the next edition's URL) before searching the web afresh. The map is built from
    the live table, so it always reflects the most recently found source per row --
    no separate static list to maintain.
    """
    subs = list(subcategories) if subcategories else None
    rows: List[Conference] = []
    if subs:
        for sub in subs:
            rows.extend(query_conferences(subcategory=sub, db_url=db_url))
    else:
        rows = query_conferences(db_url=db_url)
    out: dict = {}
    for c in rows:
        label = attendance_hint_key(c)
        if c.attendance_source and label not in out:
            out[label] = {"source": c.attendance_source, "year": c.attendance_year}
    return out


def guidelines_targets(
    db_url: str = DEFAULT_DATABASE_URL,
    today: Optional[date] = None,
    ids: "Optional[Iterable[str]]" = None,
    force: bool = False,
) -> List[Conference]:
    """Series whose submission guidelines are due for research, soonest first.

    Only series with a submission deadline still ahead are covered (guidelines
    for a closed call are of no use). Among those, a series is due when it was
    never researched, when it has no guidelines and was last researched at
    least ``GUIDELINES_RETRY_DAYS`` ago (the call may not have been posted), or
    when it was last researched at least ``GUIDELINES_RECHECK_DAYS`` ago (a new
    call may change the rules). ``force`` makes every series with a deadline
    ahead due; ``ids`` narrows the selection.
    """
    from conference_agent.config import GUIDELINES_RECHECK_DAYS, GUIDELINES_RETRY_DAYS

    today = today or date.today()
    wanted = set(ids) if ids is not None else None
    engine = get_engine(db_url)
    due: list = []
    with Session(engine) as session:
        for row in session.query(ConferenceRow).all():
            if wanted is not None and row.id not in wanted:
                continue
            ahead = [
                d
                for k in KINDS
                if (d := getattr(row, f"upcoming_{k}_deadline")) and d >= today
            ]
            if not ahead:
                continue
            checked = row.guidelines_checked
            age = (today - checked).days if checked else None
            empty = not (row.abstract_guidelines or row.paper_guidelines)
            if (
                force
                or age is None
                or (empty and age >= GUIDELINES_RETRY_DAYS)
                or age >= GUIDELINES_RECHECK_DAYS
            ):
                due.append((min(ahead), row.name, _row_to_model(row)))
    return [conf for _, _, conf in sorted(due, key=lambda t: (t[0], t[1]))]


def record_guidelines(
    found: "dict[str, dict]",
    researched: Iterable[str],
    db_url: str = DEFAULT_DATABASE_URL,
    today: Optional[date] = None,
) -> int:
    """Store researched guidelines and stamp ``guidelines_checked``.

    ``found`` maps a row id to ``{"abstract_guidelines": ..., "paper_guidelines":
    ...}``; a blank value keeps the stored text, and a pinned field is left as
    it is. Every id in ``researched`` is stamped, found or not, so a call that is
    not posted yet is retried only after ``GUIDELINES_RETRY_DAYS``. Returns the
    number of rows whose guidelines changed.
    """
    today = today or date.today()
    engine = get_engine(db_url)
    changed = 0
    with Session(engine) as session:
        for row_id in researched:
            row = resolve_row(session, row_id)
            if row is None:
                continue
            pinned = set(pinned_fields(row))
            updated = False
            for field in GUIDELINE_FIELDS:
                value = normalize_guidelines((found.get(row_id) or {}).get(field))
                if value and field not in pinned and value != getattr(row, field):
                    setattr(row, field, value)
                    updated = True
            row.guidelines_checked = today
            changed += updated
        session.commit()
    return changed


def registration_targets(
    db_url: str = DEFAULT_DATABASE_URL,
    today: Optional[date] = None,
    ids: "Optional[Iterable[str]]" = None,
    force: bool = False,
) -> List[Conference]:
    """Series whose upcoming registration dates are due for research, soonest first.

    Only series with an upcoming date (a deadline or the meeting) still ahead
    are covered. Among those, a series is due when it was never researched; when
    its upcoming registration is blank or not yet in the line format and it was
    last researched at least ``REGISTRATION_RETRY_DAYS`` ago (registration may
    not be open yet); or when it was last researched at least
    ``REGISTRATION_RECHECK_DAYS`` ago (dates get added as the meeting nears).
    ``force`` makes every series with a date ahead due; ``ids`` narrows the
    selection. A pinned upcoming registration is never due.
    """
    from conference_agent.config import REGISTRATION_RECHECK_DAYS, REGISTRATION_RETRY_DAYS
    from conference_agent.models import is_structured_registration

    today = today or date.today()
    wanted = set(ids) if ids is not None else None
    engine = get_engine(db_url)
    due: list = []
    with Session(engine) as session:
        for row in session.query(ConferenceRow).all():
            if wanted is not None and row.id not in wanted:
                continue
            if "upcoming_registration" in pinned_fields(row):
                continue
            ahead = [
                d
                for f in (*(f"upcoming_{k}_deadline" for k in KINDS), "upcoming_start_date", "upcoming_end_date")
                if (d := getattr(row, f)) and d >= today
            ]
            if not ahead:
                continue
            checked = row.registration_checked
            age = (today - checked).days if checked else None
            incomplete = not is_structured_registration(row.upcoming_registration)
            if (
                force
                or age is None
                or (incomplete and age >= REGISTRATION_RETRY_DAYS)
                or age >= REGISTRATION_RECHECK_DAYS
            ):
                start = row.upcoming_start_date or min(ahead)
                due.append((start, row.name, _row_to_model(row)))
    return [conf for _, _, conf in sorted(due, key=lambda t: (t[0], t[1]))]


def record_registration(
    found: "dict[str, Optional[str]]",
    researched: Iterable[str],
    db_url: str = DEFAULT_DATABASE_URL,
    today: Optional[date] = None,
) -> int:
    """Store researched upcoming registration text and stamp ``registration_checked``.

    ``found`` maps a row id to its registration text (the line format); a blank
    value keeps the stored text, and a pinned field is left as it is. Every id
    in ``researched`` is stamped, found or not. Returns the number of rows whose
    registration changed.
    """
    today = today or date.today()
    engine = get_engine(db_url)
    changed = 0
    with Session(engine) as session:
        for row_id in researched:
            row = resolve_row(session, row_id)
            if row is None:
                continue
            value = normalize_registration(found.get(row_id))
            if (
                value
                and "upcoming_registration" not in pinned_fields(row)
                and value != row.upcoming_registration
            ):
                row.upcoming_registration = value
                changed += 1
            row.registration_checked = today
        session.commit()
    return changed


def history_targets(
    db_url: str = DEFAULT_DATABASE_URL,
    today: Optional[date] = None,
    ids: "Optional[Iterable[str]]" = None,
    force: bool = False,
) -> List[Conference]:
    """Series whose earlier editions are due for research, fewest known first.

    A series is due when it was never researched, or when it was last
    researched at least ``HISTORY_RECHECK_DAYS`` ago (each year adds an
    edition, and a roll archives it, so a recheck mainly fills gaps). Retired
    series are skipped. ``force`` makes every series due; ``ids`` narrows the
    selection. Series with the fewest known past editions come first, so a
    capped run fills the emptiest Past columns first.
    """
    from conference_agent.config import HISTORY_RECHECK_DAYS
    from conference_agent.refresh import is_retired

    today = today or date.today()
    wanted = set(ids) if ids is not None else None
    engine = get_engine(db_url)
    due: list = []
    with Session(engine) as session:
        for row in session.query(ConferenceRow).all():
            if wanted is not None and row.id not in wanted:
                continue
            conf = _row_to_model(row)
            if wanted is None and is_retired(row, today):
                continue
            checked = row.history_checked
            if force or checked is None or (today - checked).days >= HISTORY_RECHECK_DAYS:
                due.append((len(past_editions(row, today)), row.name, conf))
    return [conf for _, _, conf in sorted(due, key=lambda t: (t[0], t[1]))]


def record_history(
    found: "dict[str, list]",
    researched: Iterable[str],
    db_url: str = DEFAULT_DATABASE_URL,
    today: Optional[date] = None,
) -> int:
    """Store researched earlier editions and stamp ``history_checked``.

    ``found`` maps a row id to a list of edition dicts: ``start``, ``end``,
    ``location``, and the ``abstract`` / ``late_abstract`` / ``paper`` /
    ``decision`` deadlines (ISO dates or None). Only editions that have ended
    are kept, and an edition held by a slot (prior or upcoming) is skipped,
    since the slot is authoritative; the rest are added to ``edition_history``
    and their deadlines to the per-kind deadline history (stored entries win
    on overlap). Every id in ``researched`` is stamped, found or not. Returns
    the number of rows whose history changed.
    """
    today = today or date.today()
    engine = get_engine(db_url)
    changed = 0
    with Session(engine) as session:
        for row_id in researched:
            row = resolve_row(session, row_id)
            if row is None:
                continue
            slots = [
                s for s in (row.prior_start_date, row.upcoming_start_date) if s is not None
            ]
            editions, deadlines = [], []
            for item in found.get(row_id) or []:
                try:
                    entry = _edition_entry(item)
                except ValueError:
                    continue
                if entry is None or not _edition_ended(entry[0], entry[1], today):
                    continue
                if any(abs((s - entry[0]).days) <= NEW_EDITION_GAP_DAYS for s in slots):
                    continue
                editions.append(entry)
                for kind in HISTORY_KINDS:
                    try:
                        when = _coerce_date(item.get(kind) or None)
                    except ValueError:
                        continue
                    # A deadline belongs before its meeting (a decision may be
                    # within a few weeks of it at most).
                    if when is not None and when < today and when <= entry[0]:
                        deadlines.append((kind, when))
            updated = _add_past_editions(row, editions)
            updated = _add_past_deadlines(row, deadlines) or updated
            changed += updated
            row.history_checked = today
        session.commit()
    return changed


def query_conferences(
    subcategory: Optional[str] = None,
    category: Optional[str] = None,
    size: Optional[str] = None,
    db_url: str = DEFAULT_DATABASE_URL,
) -> List[Conference]:
    """Return stored conferences, optionally filtered by subcategory/category/size.

    ``subcategory`` filters the granular tag column; ``category`` filters the broad
    derived bucket. Both use a substring match since a row may list several tags.
    """
    engine = get_engine(db_url)
    stmt = select(ConferenceRow)
    if subcategory is not None:
        # Substring match: a row's subcategory column may list several tags
        # (e.g. "radiology, pediatrics"), so an exact match would miss it.
        stmt = stmt.where(ConferenceRow.subcategory.ilike(f"%{subcategory}%"))
    if category is not None:
        stmt = stmt.where(ConferenceRow.category.ilike(f"%{category}%"))
    if size is not None:
        stmt = stmt.where(ConferenceRow.size == size)
    stmt = stmt.order_by(ConferenceRow.upcoming_start_date.is_(None), ConferenceRow.upcoming_start_date)
    with Session(engine) as session:
        return [_row_to_model(row) for row in session.scalars(stmt)]


def delete_conferences(ids: Iterable[str], db_url: str = DEFAULT_DATABASE_URL) -> int:
    """Delete the rows with the given ids; returns the number removed.

    Only the manual ``conference-agent delete`` path calls this -- retired series
    are otherwise never deleted (see ``refresh.is_retired``). A field survey may
    find a deleted series again.
    """
    engine = get_engine(db_url)
    removed = 0
    with Session(engine) as session:
        for row_id in ids:
            row = session.get(ConferenceRow, row_id)
            if row is not None:
                session.delete(row)
                removed += 1
        session.commit()
    return removed


def resolve_row(session: Session, row_id: str) -> "ConferenceRow | None":
    """The row with id *row_id*, following ``id_aliases`` from a former id."""
    seen: set[str] = set()
    while row_id and row_id not in seen:
        row = session.get(ConferenceRow, row_id)
        if row is not None:
            return row
        seen.add(row_id)
        alias = session.get(IdAliasRow, row_id)
        row_id = alias.new_id if alias else None
    return None


def match_row(
    session: Session,
    name: str,
    acronym: "str | None" = None,
    subcategories: "Iterable[str] | None" = None,
) -> "ConferenceRow | None":
    """The stored series a discovered or researched conference refers to.

    Names are the index, so a name match (by id, or a former id after a rename)
    wins. Discovery does not always reproduce a stored name verbatim (it has
    reported "RECOMB" both as "Research in Computational Molecular Biology" and
    with an "International Conference on" prefix), so with no name match a
    record still updates the one row with the same acronym *and* an overlapping
    subcategory. A same-acronym series in an unrelated field matches nothing
    and becomes its own row.
    """
    row = resolve_row(session, name_id(name)) if name else None
    if row is not None or not acronym:
        return row
    wanted = set(subcategories or ())
    if not wanted:
        return None
    candidates = [
        r
        for r in session.scalars(
            select(ConferenceRow).where(func.upper(ConferenceRow.acronym) == acronym.strip().upper())
        )
        if wanted & set(normalize_subcategories(r.subcategory or ""))
    ]
    return candidates[0] if len(candidates) == 1 else None


def release_ids(ids: Iterable[str], db_url: str = DEFAULT_DATABASE_URL) -> None:
    """Forget that *ids* were ever former ids, so new series can take them.

    Adding a series under a name a renamed series used to have makes that name's
    id current again; without this, the alias would route it to the renamed row.
    """
    engine = get_engine(db_url)
    with Session(engine) as session:
        for row_id in ids:
            alias = session.get(IdAliasRow, row_id)
            if alias is not None:
                session.delete(alias)
        session.commit()


def resolve_ids(ids: Iterable[str], db_url: str = DEFAULT_DATABASE_URL) -> dict:
    """Map each id (current or former) to the current id, dropping unknown ones."""
    engine = get_engine(db_url)
    out: dict = {}
    with Session(engine) as session:
        for row_id in ids:
            row = resolve_row(session, row_id)
            if row is not None:
                out[row_id] = row.id
    return out


def former_ids(db_url: str = DEFAULT_DATABASE_URL) -> dict:
    """Every former id that still leads to a row, mapped to that row's current id."""
    engine = get_engine(db_url)
    with Session(engine) as session:
        old_ids = list(session.scalars(select(IdAliasRow.old_id)))
    return resolve_ids(old_ids, db_url=db_url)


def set_acronym(row_id: str, acronym: str, db_url: str = DEFAULT_DATABASE_URL) -> None:
    """Change a series' acronym. The id follows the name, so it is unaffected."""
    engine = get_engine(db_url)
    with Session(engine) as session:
        row = session.get(ConferenceRow, row_id)
        if row is None:
            raise ValueError(f"no conference with id {row_id}")
        row.acronym = acronym.strip()
        session.commit()


def rename_conference(row_id: str, new_name: str, db_url: str = DEFAULT_DATABASE_URL) -> str:
    """Rename a series, moving it to its new name's id; returns the new id.

    The former id is kept in ``id_aliases`` so links, calendar UIDs, and
    subscriptions that carry it still resolve. Raises ``ValueError`` when the new
    name is empty or already names another series.
    """
    new_name = " ".join(new_name.split())
    new_id = name_id(new_name)
    if not new_id:
        raise ValueError("the new name must contain at least one ASCII letter or digit")
    engine = get_engine(db_url)
    with Session(engine) as session:
        row = session.get(ConferenceRow, row_id)
        if row is None:
            raise ValueError(f"no conference with id {row_id}")
        if new_id != row_id:
            if session.get(ConferenceRow, new_id) is not None:
                raise ValueError(f"'{new_name}' already names another conference")
            session.execute(
                text(f"UPDATE {ConferenceRow.__tablename__} SET id = :new, name = :name WHERE id = :old"),  # nosec B608
                {"new": new_id, "name": new_name, "old": row_id},
            )
            session.merge(IdAliasRow(old_id=row_id, new_id=new_id))
            # The new id is current again if it was ever a former one.
            alias = session.get(IdAliasRow, new_id)
            if alias is not None:
                session.delete(alias)
        else:
            row.name = new_name
        session.commit()
    return new_id
