"""Command-line interface for conference_agent.

Subcommands:
  discover  — run the discovery agent and store results (optionally email a summary);
              `discover --guidelines` researches the submission guidelines,
              `discover --registration` the upcoming registration dates,
              `discover --history` the earlier editions
  add       — manually add conferences from flags, a CSV, or JSON (no API);
              `add --update` changes existing ones, `add --fields` prints the
              field vocabulary it accepts
  delete    — delete a conference manually
  lookup    — print the unique values of columns, optionally over a search
              (the website's boolean query, falling back to its keyword match)
  info      — print one conference's row (or chosen columns) by id or acronym
"""

from __future__ import annotations

import argparse
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Optional, Sequence

from conference_agent.config import (
    ANTHROPIC_API_KEY_ENV,
    DEFAULT_DATABASE_URL,
)
from conference_agent.discover import (
    DEFAULT_BACKEND,
    DISCOVERY_BACKENDS,
    BackendUnavailableError,
)
from conference_agent.models import (
    ARCHIVAL_CHOICES,
    CATEGORIES,
    CCF_EDITION,
    CCF_RANKS,
    CONFERENCE_FORMATS,
    CORE_EDITION,
    CORE_RANKS,
    ConferenceSize,
    RemoteOption,
    name_id,
    normalize_archival,
    normalize_categories,
    normalize_ccf_rank,
    normalize_core_rank,
    normalize_subcategories,
    parse_acceptance_rates,
)
from conference_agent.web.search import RESULT_COLUMNS, row_to_dict

# --- Field registry --------------------------------------------------------
#
# Entries are indexed by `conference_name`: `add` refuses a name that already
# exists, and `add --update` / `delete` find their row by it. Names compare by
# their id (`models.name_id`, a slug), so case, accents, punctuation, and spacing
# do not distinguish two names. Two series may share an acronym.
#
# One table of the fields `add` accepts, and the single source of truth for all
# three input paths: the flags, the --csv header, and the --json record keys.
# The argparse flags below are generated from it, `_build_record` maps it to
# stored field names, and `conference-agent add --fields` prints it -- so a new field
# is added here once and every path picks it up together.
#
# `column` is the table-facing name (a `--flag` with dashes, a CSV header, or a
# JSON key); `field` is the stored record field. The derived columns (month,
# size, category) are outputs, never inputs, so they are not listed here.


@dataclass(frozen=True)
class _Field:
    column: str  # table-facing name: --flag / CSV header / JSON key
    field: str  # stored record field
    kind: str  # "text" | "date" | "int" | "enum" | "bool" | "tags" | "dates" | "extensions" | "past_deadlines" | "past_editions"
    help: str
    # The allowed values of an "enum" field (blank: the remote options).
    choices: tuple = ()

    @property
    def enum_choices(self) -> list[str]:
        return list(self.choices) or [o.value for o in RemoteOption]


# Scalar fields: one value, mapped straight through to a stored field. Generated
# into `--flag` arguments in the order listed here.
_SCALAR_FIELDS = (
    _Field(
        "conference_acronym", "acronym", "text",
        "Short name, e.g. 'RSNA' (the table links it to the url). Omit when the "
        "series has no acronym. Several series may share one",
    ),
    _Field(
        "conference_name", "name", "text",
        "Full conference name, e.g. 'Radiological Society of North America "
        "Annual Meeting'. Required: entries are indexed by it, so `add` fails "
        "if it already exists and --update / `delete` fail if it does not",
    ),
    _Field(
        "new_conference_name", "new_name", "text",
        "With --update: rename the conference. Its id, page URL, and calendar "
        "event ids follow the new name; the old ones keep resolving",
    ),
    _Field(
        "location", "upcoming_location", "text",
        "Upcoming edition's host city / venue, e.g. 'Chicago, IL'",
    ),
    _Field(
        "stable_location", "stable_location", "bool",
        "Whether the conference is held in the same place every edition (e.g. "
        "RSNA in Chicago): true or false. A prior edition's location is then "
        "shown as current",
    ),
    _Field(
        "attendance", "attendance", "int",
        "Typical annual attendee count, e.g. 45000 (the Size column is derived "
        "from this automatically)",
    ),
    _Field(
        "attendance_year", "attendance_year", "int",
        "Year the attendance figure describes, e.g. 2025",
    ),
    _Field(
        "attendance_source", "attendance_source", "text",
        "Source URL the attendance figure was taken from (stored for provenance)",
    ),
    _Field(
        "ccf", "ccf_rank", "enum",
        "China Computer Federation recommended-list rank, as published in "
        f"{CCF_EDITION}: " + " / ".join(CCF_RANKS) + ". Computer-science venues only; "
        "leave unset when the venue is not on the list",
        CCF_RANKS,
    ),
    _Field(
        "core", "core_rank", "enum",
        f"CORE conference rank, as published in {CORE_EDITION}: "
        + " / ".join(CORE_RANKS) + ". Leave unset when the venue is unlisted or "
        "listed as National, Regional, or Unranked",
        CORE_RANKS,
    ),
    _Field(
        "archival", "archival", "enum",
        "Whether accepted submissions are published in archival proceedings: "
        "yes (a citable proceedings volume or journal, including a journal "
        "abstract supplement) or no (non-archival, so the work may also be "
        "submitted elsewhere). true / false and 1 / 0 are accepted too. Leave "
        "unset when unknown",
        ARCHIVAL_CHOICES,
    ),
    _Field(
        "acceptance_rates", "acceptance_rates", "text",
        "Published acceptance statistics, one entry per year (newline- or "
        "';'-separated): 'YEAR | ACCEPTED/SUBMITTED | SOURCE', or "
        "'YEAR | RATE% | SOURCE' when only the rate is published (the source URL "
        "is optional). e.g. '2026 | 4167/23680 | https://...'. A year given "
        "replaces the stored entry for that year; other years are kept. In JSON, "
        "also a list of {year, accepted, submitted, rate, source} objects",
    ),
    _Field(
        "remote_option", "remote_option", "enum",
        "Remote attendance option: " + " / ".join(o.value for o in RemoteOption),
    ),
    _Field(
        "cost", "upcoming_cost", "text",
        "Upcoming edition's registration cost: 'Tier: price' lines (Early bird, Regular, "
        "Late, Trainee, Virtual, Notes), ';'- or newline-separated",
    ),
    _Field("url", "url", "text", "Official conference website (the conference-name link)"),
    _Field("notes", "notes", "text", "Free-form notes"),
    _Field(
        "abstract_due", "upcoming_abstract_deadline", "date",
        "Upcoming abstract submission deadline. When an edition publishes two "
        "abstract deadlines, this is always the EARLIER, primary one",
    ),
    _Field(
        "late_abstract_due", "upcoming_late_abstract_deadline", "date",
        "Upcoming late abstract deadline: the second, later abstract deadline "
        "some series publish -- a poster-only deadline after a talk-only main "
        "one (CSHL Biological Data Science), or a late-breaking / late-poster "
        "round (ASHG, ISMB, RECOMB). Leave unset for the majority of series, "
        "which publish a single abstract deadline",
    ),
    _Field(
        "paper_due", "upcoming_paper_deadline", "date",
        "Upcoming full-paper / manuscript deadline (proceedings venues only -- "
        "leave unset for abstract-only meetings)",
    ),
    _Field(
        "decision_due", "upcoming_decision_deadline", "date",
        "Upcoming acceptance decision (author notification) date: when the main "
        "submission round's authors hear back",
    ),
    _Field(
        "registration", "upcoming_registration", "text",
        "Upcoming registration dates, one 'Label: value' item each (newline- or "
        "';'-separated), only those published: 'Opens', 'Early bird deadline', "
        "'Final deadline', 'Refund deadline' (any date spelling; stored as "
        "YYYY-MM-DD, or YYYY-MM for a month), and 'Notes' only for what the "
        "dates cannot say. e.g. 'Opens: 2027-01-05; Early bird deadline: "
        "2027-03-01'. In JSON, also an object with keys opens / "
        "early_bird_deadline / final_deadline / refund_deadline / notes",
    ),
    _Field(
        "abstract_time", "abstract_time", "text",
        "Time of day the abstract deadline closes. 24-hour ('23:59') or 12-hour "
        "('11:59 PM'); stored as 24-hour HH:MM",
    ),
    _Field(
        "abstract_timezone", "abstract_timezone", "text",
        "Zone of the abstract deadline time: AoE, UTC, a region code (ET, CT, MT, "
        "PT, CET, ...; EST/EDT and 'Eastern Time' are accepted), UTC+N, or an IANA "
        "name. The region code covers daylight time",
    ),
    _Field(
        "late_abstract_time", "late_abstract_time", "text",
        "Time of day the late abstract deadline closes (see --abstract-time)",
    ),
    _Field(
        "late_abstract_timezone", "late_abstract_timezone", "text",
        "Zone of the late abstract deadline time (see --abstract-timezone)",
    ),
    _Field(
        "paper_time", "paper_time", "text",
        "Time of day the paper deadline closes (see --abstract-time)",
    ),
    _Field(
        "paper_timezone", "paper_timezone", "text",
        "Zone of the paper deadline time (see --abstract-timezone)",
    ),
    _Field(
        "deadline_time", "deadline_time", "text",
        "Shorthand for the six *_time / *_timezone fields: free text such as "
        "'11:59 PM ET' (applied to every deadline the conference has) or one "
        "'abstract: 5 PM ET' / 'paper: 23:59 AoE' entry per line. Parsed into the "
        "structured fields; any explicit *_time / *_timezone value wins",
    ),
    _Field(
        "abstract_guidelines", "abstract_guidelines", "text",
        "Abstract submission requirements, free text: a paragraph or one '- ' "
        "bullet per line (word or character limit, required structure, figures, "
        "number of submissions, ...). Leave out deadlines; they have their own fields",
    ),
    _Field(
        "paper_guidelines", "paper_guidelines", "text",
        "Full-paper submission requirements, free text: a paragraph or one '- ' "
        "bullet per line (page limit, template, anonymization, supplementary "
        "material, ...); no deadlines. Leave unset for abstract-only meetings",
    ),
    _Field(
        "prior_abstract_due", "prior_abstract_deadline", "date",
        "Prior edition's abstract submission deadline",
    ),
    _Field(
        "prior_late_abstract_due", "prior_late_abstract_deadline", "date",
        "Prior edition's late abstract deadline (see --late-abstract-due)",
    ),
    _Field(
        "prior_paper_due", "prior_paper_deadline", "date",
        "Prior edition's full-paper / manuscript deadline",
    ),
    _Field(
        "prior_decision_due", "prior_decision_deadline", "date",
        "Prior edition's acceptance decision (author notification) date",
    ),
    _Field(
        "prior_registration", "prior_registration", "text",
        "Prior edition's registration dates, in the same format as registration",
    ),
    _Field(
        "prior_location", "prior_location", "text",
        "Prior edition's host city / venue",
    ),
    _Field(
        "prior_cost", "prior_cost", "text",
        "Prior edition's registration cost ('Tier: price' lines, as for cost)",
    ),
)

# Fields whose value is not a plain scalar, handled explicitly in
# `_build_record`. Listed here so `conference-agent add --fields` documents the whole
# input vocabulary in one place.
_COMPOSITE_FIELDS = (
    _Field(
        "subcategory", "subcategory", "tags",
        "One or more specific-field tags, e.g. radiology 'machine learning' "
        "(comma-separated in a CSV cell)",
    ),
    _Field(
        "category", "category", "tags",
        "One or more broad categories, usually from: " + " / ".join(CATEGORIES)
        + " (any other value is kept as entered; comma-separated in a CSV cell)",
    ),
    _Field(
        "format", "format", "tags",
        "Submission/presentation format(s) offered, any of: "
        + " / ".join(CONFERENCE_FORMATS),
    ),
    _Field(
        "conference_dates", "upcoming_start_date + upcoming_end_date", "dates",
        "Upcoming conference date(s): START [END] (space-separated in a CSV cell)",
    ),
    _Field(
        "prior_conference_dates", "prior_start_date + prior_end_date", "dates",
        "Prior edition's conference date(s): START [END]",
    ),
    _Field(
        "deadline_extensions",
        "abstract_deadline_extension + late_abstract_deadline_extension "
        "+ paper_deadline_extension",
        "extensions",
        "Deadline extension history: one entry per extension, each a type "
        "(abstract / late abstract / paper), the original date, and the extended "
        "date. Added to the stored history; entries whose extended date is more "
        "than 5 years old are not kept",
    ),
    _Field(
        "past_deadlines",
        "abstract_deadline_history + late_abstract_deadline_history "
        "+ paper_deadline_history + decision_deadline_history",
        "past_deadlines",
        "Past deadlines of earlier editions: one entry per date, each a type "
        "(abstract / late abstract / paper / decision) and the date (not after today). "
        "Added to the stored history, which the Past columns list with the "
        "prior edition's deadline",
    ),
    _Field(
        "past_editions",
        "edition_history",
        "past_editions",
        "Earlier editions: one entry per edition, each a start date, an end "
        "date (or '-'), and a location (may be blank). Added to the stored "
        "history, which the Past conference dates and Past locations columns "
        "list with the prior edition",
    ),
)

# Table-facing column -> stored field, for the scalar fields. The raw stored
# field names are accepted as aliases too (each field maps to itself), so the web
# table's "Export CSV" re-imports unchanged. `size` is derived, so it is accepted
# from an export and ignored on write.
_COLUMN_TO_FIELD = {f.column: f.field for f in _SCALAR_FIELDS}
_COLUMN_TO_FIELD.update({f.field: f.field for f in _SCALAR_FIELDS})
_COLUMN_TO_FIELD.update(
    {
        "name": "name",
        "remote": "remote_option",
        "size": "size",  # accepted from a CSV export but ignored on write (derived)
        "prior_start_date": "prior_start_date",
        "prior_end_date": "prior_end_date",
        "upcoming_start_date": "upcoming_start_date",
        "upcoming_end_date": "upcoming_end_date",
    }
)


def _yes_no(value: str) -> str:
    """argparse type for a yes/no flag: ``yes`` / ``no`` from any accepted
    spelling (yes/no, true/false, 1/0); other text is left for ``choices`` to
    reject."""
    try:
        parsed = normalize_archival(value)
    except ValueError:
        return str(value).strip().lower()
    return {True: "yes", False: "no"}.get(parsed, str(value).strip().lower())


def _flag_for(column: str) -> str:
    """The `--flag` spelling of a table-facing column name."""
    return "--" + column.replace("_", "-")


# Legacy shorthand: older CSV/JSON files (and the hidden --conference flag) carry
# one "conference" value in the table's "ACRONYM — Name" display form. Split on the first spaced
# dash/colon so hyphenated names (e.g. "Computer-Assisted") survive: the left side
# is the acronym (the row key), the right side the full name. A bare value (no
# separator) is just the acronym.
_CONFERENCE_SPLIT = re.compile(r"\s+[-—–:]\s+")


def _parse_conference(value: str) -> tuple[str, "str | None"]:
    parts = _CONFERENCE_SPLIT.split(value.strip(), maxsplit=1)
    acronym = parts[0].strip()
    name = parts[1].strip() if len(parts) > 1 and parts[1].strip() else None
    return acronym, name


def _build_record(fields: dict) -> dict:
    """Build a storage record from table-facing column/flag values.

    ``fields`` maps the table's column names -- the vocabulary defined by
    :data:`_SCALAR_FIELDS` + :data:`_COMPOSITE_FIELDS`, shared by the flags, the
    ``--csv`` header, and the ``--json`` record keys -- to their (string or list)
    values. Run ``conference-agent add --fields`` to print the full vocabulary.
    The raw stored field names are accepted as aliases too, so a table CSV export
    round-trips (the derived ``size``, ``*_month``, and ``airports`` columns are
    accepted but ignored on write). Returns a dict keyed by stored field names,
    suitable for ``merge_records`` / ``Conference``.
    """
    record: dict = {}
    # Identity: conference_acronym / conference_name (or the raw acronym / name
    # columns of an export) are the fields; the legacy combined "conference"
    # value is parsed first so explicit fields win over it.
    if fields.get("conference"):
        acronym, name = _parse_conference(str(fields["conference"]))
        if acronym:
            record["acronym"] = acronym
        if name:
            record["name"] = name

    for column, field in _COLUMN_TO_FIELD.items():
        value = fields.get(column)
        if value not in (None, ""):
            record[field] = value.strip() if field in ("acronym", "name") else value

    if not record.get("acronym") and fields.get("id"):
        record["acronym"] = str(fields["id"]).strip()

    # Subcategory and category (the granular and broad tag columns): a list
    # (flags) or a delimited cell (csv), singular or plural column name.
    for key in ("subcategory", "category"):
        value = fields.get(key)
        if value in (None, "", []):
            value = fields.get(key.replace("y", "ies"))
        if value not in (None, "", []):
            record[key] = value

    # Formats (abstract/paper/poster/oral): a list (flags) or a delimited cell
    # (csv). Accepts the singular "format" or plural "formats" column; normalized
    # downstream. Mirrors subcategory -- multi-valued, handled separately here.
    formats = fields.get("format")
    if formats in (None, "", []):
        formats = fields.get("formats")
    if formats not in (None, "", []):
        record["format"] = formats

    # conference_dates is a START [END] pair: a list (flags) or a
    # whitespace-separated cell (csv), mirroring the table's single dates column.
    # The prior edition's pair works the same way under prior_conference_dates.
    for column, start_field, end_field in (
        ("conference_dates", "upcoming_start_date", "upcoming_end_date"),
        ("prior_conference_dates", "prior_start_date", "prior_end_date"),
    ):
        dates = fields.get(column)
        if dates in (None, "", []):
            continue
        parts = dates if isinstance(dates, list) else str(dates).split()
        if len(parts) > 2:
            raise ValueError(f"{column} takes at most two dates: START [END].")
        if parts:
            record[start_field] = parts[0]
        if len(parts) == 2:
            record[end_field] = parts[1]

    # Extension history: objects (json), TYPE ORIGINAL EXTENDED triples (the
    # repeated flag), or ";"-separated entries (csv). Parsed here so a malformed
    # entry is reported before anything is written.
    extensions = fields.get("deadline_extensions")
    if extensions not in (None, "", []):
        from conference_agent.database import parse_deadline_extensions

        record["deadline_extensions"] = parse_deadline_extensions(extensions)

    # Past deadlines: {type, date} objects (json), TYPE DATE pairs (the repeated
    # flag), or ";"-separated entries (csv). A table CSV export carries them as
    # the per-kind history columns instead, which are folded in here too.
    from conference_agent.database import (
        HISTORY_COLUMNS,
        parse_deadline_history,
        parse_past_deadlines,
    )

    past = parse_past_deadlines(fields.get("past_deadlines"))
    for column in HISTORY_COLUMNS:
        if fields.get(column) not in (None, "", []):
            kind = column.removesuffix("_deadline_history")
            past += [(kind, d) for d in parse_deadline_history(fields[column])]
    if past:
        record["past_deadlines"] = past

    # Past editions: {start, end, location} objects (json), START END LOCATION
    # (the repeated flag), or "START | END | LOCATION" entries separated by
    # ";" or newlines (csv; the exported edition_history column re-imports so).
    from conference_agent.database import parse_past_editions

    editions = []
    for key in ("past_editions", "edition_history"):
        value = fields.get(key)
        if value in (None, "", []):
            continue
        if isinstance(value, list) and value and isinstance(value[0], list):
            value = [" ".join(v) for v in value]  # the repeated flag
        editions += parse_past_editions(value)
    if editions:
        record["past_editions"] = editions
    return record


# --- lookup ----------------------------------------------------------------
#
# `lookup` lists the unique values of the table's columns (the API / snapshot
# columns) across a search. Multi-valued tag columns are split so each tag is
# one value; `increasing` ranks size by magnitude rather than by name.
# ``location`` / ``cost`` are the displayed values (upcoming, else prior), each
# placed just before its upcoming column so the order matches the site's table.
_LOOKUP_DISPLAYED = ("location", "cost")
_LOOKUP_COLUMNS = tuple(
    c
    for col in RESULT_COLUMNS
    for c in (
        (col.removeprefix("upcoming_"), col)
        if col.removeprefix("upcoming_") in _LOOKUP_DISPLAYED
        else (col,)
    )
)
_LOOKUP_TAG_COLUMNS = {"category", "subcategory", "format"}
_LOOKUP_SORTS = ("alphabetical", "reversealphabetical", "increasing", "decreasing")
_SIZE_ORDER = {s.value: i for i, s in enumerate(reversed(list(ConferenceSize)))}


# `lookup` and `info` are read-only, so by default they search the live site's
# published snapshot (see `conference_agent.live`) rather than a local copy.
_READ_COMMANDS = ("lookup", "info")
_LOCAL_HELP = (
    "Search the local database (--db, default %s) instead of the live site."
    % DEFAULT_DATABASE_URL
)
_REFRESH_HELP = (
    "Check the live site for a newer catalog even if it was already checked today "
    "(by default it is checked once a day and the cached copy is used after that)."
)


_MAINTAINER_COMMANDS = ("discover", "add", "delete")


def is_development_install() -> bool:
    """Whether the package runs from a source checkout (e.g. ``pip install -e .``).

    The maintainer commands (`add`, `delete`, `discover`) edit the database the
    live site is built from, so they come only with a clone of the repository;
    a regular ``pip install`` provides just `lookup` and `info`.
    """
    root = Path(__file__).resolve().parent.parent
    return (root / "pyproject.toml").is_file()


def _add_maintainer_parsers(sub) -> None:
    """Register the `discover`, `add`, and `delete` subcommands."""
    p_discover = sub.add_parser(
        "discover",
        description="Search for conferences and store them. With no filter, every "
        "subcategory in the table is surveyed (one agent run per field). "
        "--subcategory / --category limit the survey to those fields. "
        "--conference-name / --size instead re-check matching stored series only "
        "(no new series are added); any --subcategory / --category also narrows "
        "that selection. --airports looks up the Airports column instead of "
        "running the agent, --guidelines researches the Abstract / Paper "
        "guidelines columns, --registration the Registration column, and --history the past editions (the Past columns). Run `discover --options` for the valid values.",
    )
    p_discover.add_argument(
        "--options",
        action="store_true",
        help="List the valid values for each filter flag and exit",
    )
    p_discover.add_argument(
        "--subcategory",
        action="append",
        help="Subcategory (specific field) to search, e.g. radiology (repeatable)",
    )
    p_discover.add_argument(
        "--category",
        action="append",
        metavar="CATEGORY",
        help="Broad category to search; expands to the subcategories of the "
        "stored series in it (repeatable)",
    )
    p_discover.add_argument(
        "--conference-name",
        action="append",
        metavar="TEXT",
        help="Re-check this stored series, by its full name (repeatable)",
    )
    p_discover.add_argument(
        "--size",
        action="append",
        choices=[s.value for s in ConferenceSize],
        metavar="SIZE",
        help="Re-check stored series of this size (repeatable)",
    )
    p_discover.add_argument(
        "--backend",
        choices=DISCOVERY_BACKENDS,
        default=DEFAULT_BACKEND,
        help="Discovery backend: 'claude-code' (default) drives the local Claude "
        "Code CLI on your subscription (cheaper); 'api' uses the Anthropic API "
        "(requires ANTHROPIC_API_KEY and credits).",
    )
    p_discover.add_argument(
        "--model",
        help="Override the model id (defaults to the config model for --backend "
        "api, or Claude Code's configured model for --backend claude-code).",
    )
    p_discover.add_argument("--email", action="store_true", help="Email a summary when finished")
    p_discover.add_argument(
        "--airports",
        nargs="?",
        const="changed",
        choices=["changed", "all"],
        help="Instead of running the agent, look up the airports near each "
        "conference's location (OpenStreetMap Nominatim + OurAirports; needs "
        "network access) and whether it is a specific venue. 'changed' (the "
        "default) looks up only locations that changed since the last lookup; "
        "'all' looks up every location again. --conference-name / --size / "
        "--subcategory / --category limit the series covered. The scheduled job "
        "runs this after each refresh.",
    )
    p_discover.add_argument(
        "--openreview",
        nargs="?",
        const="sync",
        choices=["sync", "dry-run"],
        help="Instead of running the agent, link series to their OpenReview "
        "venue and write the deadlines OpenReview publishes (public API, no "
        "account; needs network access). 'dry-run' reports what would change "
        "without writing. --conference-name / --size / --subcategory / "
        "--category limit the series synced. The scheduled watch run does this "
        "first.",
    )
    p_discover.add_argument(
        "--openreview-link",
        nargs=2,
        metavar=("ID", "VENUE"),
        help="Set a series' OpenReview link by hand: VENUE is a venue id with or "
        "without the year templated (ICLR.cc/2026/Conference or "
        "ICLR.cc/{year}/Conference), 'none' to never link it, or 'auto' to let "
        "the next sync match it again.",
    )
    p_discover.add_argument(
        "--registration",
        nargs="?",
        const="due",
        choices=["due", "all"],
        help="Instead of surveying, research the upcoming edition's registration "
        "dates (Opens / Early bird deadline / Final deadline / Refund deadline / "
        "Notes) of series with an upcoming date still ahead. 'due' (the default) "
        "covers those never researched, those whose registration is blank or not "
        "in that format last researched 14+ days ago, and those last researched "
        "45+ days ago, at most 15 per run, soonest meeting first; 'all' covers "
        "every series with a date ahead, with no cap. --conference-name / --size "
        "/ --subcategory / --category limit the series covered. The scheduled job "
        "runs this after each refresh.",
    )
    p_discover.add_argument(
        "--history",
        nargs="?",
        const="due",
        choices=["due", "all"],
        help="Instead of surveying, research each series' earlier editions of the "
        "last 5 years (meeting dates, location, and the abstract / late abstract "
        "/ paper / decision deadlines) for the Past columns. 'due' (the default) "
        "covers those never researched and those last researched 365+ days ago, "
        "at most 15 per run, fewest known past editions first; 'all' covers every "
        "series, with no cap. --conference-name / --size / --subcategory / "
        "--category limit the series covered. The scheduled job runs this after "
        "each refresh.",
    )
    p_discover.add_argument(
        "--guidelines",
        nargs="?",
        const="due",
        choices=["due", "all"],
        help="Instead of surveying, research the Abstract / Paper guidelines "
        "(submission requirements) of series with a submission deadline still "
        "ahead. 'due' (the default) covers those never researched, those with "
        "no guidelines last researched 14+ days ago, and those last researched "
        "120+ days ago, at most 15 per run, soonest deadline first; 'all' covers "
        "every series with a deadline ahead, with no cap. --conference-name / "
        "--size / --subcategory / --category limit the series covered. The "
        "scheduled job runs this after each refresh.",
    )

    p_add = sub.add_parser(
        "add",
        description="Add or update conferences without the discovery "
        "agent. Entries are indexed by --conference-name: `add` fails if the name "
        "already exists, and --update fails if it does not. "
        "Three interchangeable inputs -- flags for one conference, --csv or "
        "--json for many -- all share one field vocabulary; run "
        "`conference-agent add --fields` to print it (or `--fields json` for a "
        "machine-readable schema). The flags mirror the web table's columns; the "
        "Category, Size and month columns are derived on write and cannot be set "
        "by hand. --update writes only the fields you supply, so an existing "
        "series keeps the rest of its data; add --overwrite to replace the whole "
        "row (unsupplied fields are cleared).",
    )
    p_add.add_argument(
        "--csv",
        help="CSV file whose header columns are the field names printed by "
        "`conference-agent add --fields` (the flag names without the leading dashes). "
        "The web table's 'Export CSV' is a valid input -- the raw stored field "
        "names are accepted as aliases and the derived 'size' / 'category' / "
        "'*_month' columns are ignored on write. Each row is one conference.",
    )
    p_add.add_argument(
        "--json",
        dest="json_path",
        help="JSON file holding one record object, or a list of them, keyed by "
        "the same field names as --csv. The most convenient path for an agent: "
        "run `conference-agent add --fields json` for the machine-readable schema.",
    )
    # Legacy combined "ACRONYM - Name" shorthand, superseded by
    # --conference-acronym / --conference-name; kept so older scripts still run.
    p_add.add_argument("--conference", help=argparse.SUPPRESS)
    p_add.add_argument(
        "--subcategory",
        nargs="+",
        metavar="TAG",
        help="One or more subcategory (specific-field) tags, space-separated, e.g. "
        "--subcategory radiology 'machine learning'.",
    )
    p_add.add_argument(
        "--category",
        nargs="+",
        metavar="TAG",
        help="One or more broad categories, space-separated, usually from: "
        + ", ".join(CATEGORIES) + " (any other value is kept as entered).",
    )
    p_add.add_argument(
        "--format",
        nargs="+",
        choices=list(CONFERENCE_FORMATS),
        metavar="FORMAT",
        help="One or more submission/presentation formats the conference offers, "
        "space-separated: any of abstract, paper, poster, oral "
        "(e.g. --format abstract poster oral)",
    )
    p_add.add_argument(
        "--conference-dates",
        nargs="+",
        metavar="YYYY-MM-DD",
        help="Upcoming conference date(s): START [END]",
    )
    p_add.add_argument(
        "--prior-conference-dates",
        nargs="+",
        metavar="YYYY-MM-DD",
        help="Prior edition's conference date(s): START [END]",
    )
    p_add.add_argument(
        "--deadline-extensions",
        nargs=3,
        action="append",
        metavar=("TYPE", "ORIGINAL", "EXTENDED"),
        help="One deadline extension: TYPE (abstract, late_abstract, or paper), "
        "then the original and extended dates (YYYY-MM-DD). Repeat the flag for "
        "more entries.",
    )
    p_add.add_argument(
        "--past-editions",
        nargs="+",
        action="append",
        metavar="START [END] [LOCATION]",
        help="One earlier edition: its start date, then optionally its end date "
        "(YYYY-MM-DD, or '-') and location (e.g. --past-editions 2023-06-01 "
        "2023-06-04 Chicago, IL). Repeat the flag for more entries.",
    )
    p_add.add_argument(
        "--past-deadlines",
        nargs=2,
        action="append",
        metavar=("TYPE", "DATE"),
        help="One past deadline of an earlier edition: TYPE (abstract, "
        "late_abstract, paper, or decision), then the date (YYYY-MM-DD). Repeat the flag "
        "for more entries.",
    )
    # Every scalar field gets a flag, generated from the registry so the flag
    # surface can never fall behind the CSV/JSON vocabulary.
    for spec in _SCALAR_FIELDS:
        kwargs: dict = {"help": spec.help}
        if spec.kind == "int":
            kwargs["type"] = int
            kwargs["metavar"] = "YYYY" if spec.column.endswith("_year") else "N"
        elif spec.kind == "date":
            kwargs["metavar"] = "YYYY-MM-DD"
        elif spec.kind == "enum":
            kwargs["choices"] = spec.enum_choices
            if spec.field == "archival":  # yes / no, also true / false / 1 / 0
                kwargs["type"] = _yes_no
            elif spec.choices:  # the rankings: accept "a*" for "A*"
                kwargs["type"] = str.upper
        elif spec.kind == "bool":
            kwargs["choices"] = ["true", "false"]
            kwargs["type"] = str.lower
        else:
            kwargs["metavar"] = "TEXT"
        p_add.add_argument(_flag_for(spec.column), dest=spec.column, **kwargs)
    p_add.add_argument(
        "--update",
        action="store_true",
        help="Update existing conferences, matched by --conference-name, instead "
        "of adding new ones (fails if a name does not exist). Only the fields "
        "you supply are written.",
    )
    p_add.add_argument(
        "--overwrite",
        action="store_true",
        help="With --update: replace the entire row instead of merging, so fields "
        "you do not supply are cleared.",
    )
    p_add.add_argument(
        "--pin",
        nargs="+",
        metavar="FIELD",
        help="Lock these fields (add's field names, e.g. url subcategory format) "
        "at their stored values so discovery never changes them. Manual edits "
        "still apply. Pins any value the same command writes.",
    )
    p_add.add_argument(
        "--unpin",
        nargs="+",
        metavar="FIELD",
        help="Release pinned fields so discovery may update them again.",
    )
    p_add.add_argument(
        "--fields",
        nargs="?",
        const="table",
        choices=["table", "json"],
        metavar="json",
        help="Print every field `add` accepts -- flag spelling, value, and "
        "meaning -- and exit without writing anything. Generated from the same "
        "registry that defines the flags, so it can never fall out of date. "
        "`--fields json` emits a machine-readable version (for an agent "
        "building a --json record).",
    )

    p_delete = sub.add_parser(
        "delete",
        description="Delete a conference, matched by --conference-name (fails if "
        "the name does not exist). A field survey may find it again.",
    )
    p_delete.add_argument(
        "--conference-name",
        required=True,
        metavar="TEXT",
        help="Full name of the conference to delete, as the table shows it",
    )
    p_delete.add_argument(
        "-y", "--yes", action="store_true", help="Skip the confirmation prompt."
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="conference-agent",
        description="Search the conference table at https://conferenceagent.vercel.app.",
        epilog="The maintainer commands (add, delete, discover) edit a local database "
        "and come only with a development install; see DEVELOPMENT.md at "
        "https://github.com/josephrich98/conference-agent.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="SQLAlchemy database URL (default: %s). `lookup` and `info` read the "
        "live site instead unless --db or --local is given." % DEFAULT_DATABASE_URL,
    )
    # The maintainer commands exist only in a development install; even there
    # they are registered without `help`, which keeps them out of the listing,
    # and `metavar` keeps them out of the usage line.
    sub = parser.add_subparsers(dest="command", required=True, metavar="{lookup,info}")
    if is_development_install():
        _add_maintainer_parsers(sub)

    p_lookup = sub.add_parser(
        "lookup",
        help="Print the unique values of one or more columns, optionally over a search",
        description="Print the unique values of each column across the conferences "
        "matching --query (all conferences when omitted). The query uses the website's "
        "search: the exact boolean query first, then, when it matches nothing or does "
        "not parse, the forgiving keyword match. Like the website, retired series are "
        "left out unless --include-retired is given.",
    )
    p_lookup.add_argument(
        "--columns",
        nargs="+",
        metavar="COLUMN",
        help="Columns to list (default: every table column). Choices: "
        + ", ".join(_LOOKUP_COLUMNS),
    )
    p_lookup.add_argument(
        "--query",
        default="",
        help='Search query, e.g. "subcategory:radiology AND size:massive" or '
        '"pediatric radiology"',
    )
    p_lookup.add_argument(
        "--sort",
        choices=_LOOKUP_SORTS,
        default="alphabetical",
        help="alphabetical (default) / reversealphabetical compare values as text; "
        "increasing / decreasing compare them by value (numbers numerically, dates "
        "chronologically, size small -> massive)",
    )
    p_lookup.add_argument(
        "--include-retired",
        action="store_true",
        help="Also search retired series (no new edition in the check window). "
        "The live site omits them, so this needs --local or --db.",
    )
    p_lookup.add_argument("--local", action="store_true", help=_LOCAL_HELP)
    p_lookup.add_argument("--refresh", action="store_true", help=_REFRESH_HELP)

    p_info = sub.add_parser(
        "info",
        help="Print one conference's row, or just the requested columns",
        description="Print the stored row of one conference, found by its id (the "
        "unique name slug) or its acronym. When an acronym is shared by several "
        "series, the matching ids are listed so you can rerun with one. Without "
        "columns the whole row is printed; otherwise only those columns.",
    )
    p_info.add_argument("identifier", metavar="ID", help="Conference id or acronym")
    p_info.add_argument(
        "columns",
        nargs="*",
        metavar="COL",
        help="Columns to print (default: the entire row). Choices: "
        + ", ".join(_LOOKUP_COLUMNS),
    )
    p_info.add_argument(
        "--json",
        action="store_true",
        help="Print JSON instead of text. Without columns this is the full record "
        "(the shape of the site's c/<id>/data.json), which `add --json` accepts "
        "back; with columns, an object of just those columns.",
    )
    p_info.add_argument("--local", action="store_true", help=_LOCAL_HELP)
    p_info.add_argument("--refresh", action="store_true", help=_REFRESH_HELP)

    return parser


def _print_discover_options(db_url: str) -> None:
    """Print the valid values for each `discover` filter flag."""
    from conference_agent.database import discovery_subcategories, distinct_categories

    def block(flag: str, values) -> None:
        print(f"{flag}:")
        for value in values:
            print(f"  {value}")
        print()

    print("--conference-name:")
    print("  any stored series' full name; list them with `conference-agent lookup --columns name`")
    print()
    block("--category", normalize_categories([*CATEGORIES, *distinct_categories(db_url)]))
    block(
        "--subcategory (fields in the table; any other field also works)",
        discovery_subcategories(db_url),
    )
    block("--size", [s.value for s in ConferenceSize])


def _discover_survey_fields(args) -> list[str]:
    """The fields a survey run searches: the given ones, else every field."""
    from conference_agent.database import discovery_subcategories, query_conferences

    if not (args.subcategory or args.category):
        return discovery_subcategories(args.db)
    fields: list[str] = []
    for sub in normalize_subcategories(args.subcategory or []):
        if sub not in fields:
            fields.append(sub)
    if args.category:
        # A category's fields are the subcategories of the stored series in it.
        wanted = set(normalize_categories(args.category))
        for conf in query_conferences(db_url=args.db):
            if wanted & set(conf.categories):
                for sub in conf.subcategories:
                    if sub not in fields:
                        fields.append(sub)
    return fields


def _discover_targets(args, errors: list[str]) -> list:
    """Stored series a re-check run covers: every filter given must match."""
    from conference_agent.database import query_conferences
    from conference_agent.models import name_id

    rows = query_conferences(db_url=args.db)
    if args.conference_name:
        by_id = {conf.id: conf for conf in rows}
        named = []
        for name in args.conference_name:
            conf = by_id.get(name_id(name))
            if conf is None:
                errors.append(
                    f"no stored conference named '{name}' "
                    "(see `conference-agent lookup --columns name`)."
                )
            elif conf not in named:
                named.append(conf)
        rows = named
    if args.size:
        rows = [c for c in rows if c.size and c.size.value in args.size]
    if args.subcategory:
        wanted = set(normalize_subcategories(args.subcategory))
        rows = [c for c in rows if wanted & set(c.subcategories)]
    if args.category:
        wanted = set(normalize_categories(args.category))
        rows = [c for c in rows if wanted & set(c.categories)]
    return rows


def _discover_airports(args) -> int:
    """`discover --airports`: fill the Airports column (no agent run)."""
    from conference_agent.airports import refresh_airports

    ids = None
    if args.conference_name or args.size or args.subcategory or args.category:
        errors: list[str] = []
        targets = _discover_targets(args, errors)
        if errors:
            for message in errors:
                print(f"Error: {message}", file=sys.stderr)
            return 1
        if not targets:
            print("No stored conferences match those filters.")
            return 0
        ids = [conf.id for conf in targets]
    counts = refresh_airports(db_url=args.db, ids=ids, force=args.airports == "all")
    print(
        f"Looked up {counts['updated']} location(s); {counts['not_found']} not found "
        f"(no airports); {counts['failed']} failed (retried next run)."
    )
    return 1 if counts["failed"] else 0


def _discover_openreview(args) -> int:
    """`discover --openreview`: write the deadlines OpenReview publishes."""
    from conference_agent.openreview_source import OpenReviewClient, sync

    ids = None
    if args.conference_name or args.size or args.subcategory or args.category:
        errors: list[str] = []
        targets = _discover_targets(args, errors)
        if errors:
            for message in errors:
                print(f"Error: {message}", file=sys.stderr)
            return 1
        ids = [conf.id for conf in targets]
    client = OpenReviewClient()
    dry_run = args.openreview == "dry-run"
    report = sync(db_url=args.db, client=client, ids=ids, link=ids is None, dry_run=dry_run)
    for row_id, reason in sorted(report.skipped.items()):
        print(f"  {row_id}: {reason}")
    print(
        ("Would update" if dry_run else "Updated")
        + f" {len(report.updated)} series from OpenReview; "
        f"{len(report.covered)} have a complete upcoming edition; "
        f"{len(report.linked)} newly linked; {len(report.failed)} failed "
        f"({client.requests} requests)."
    )
    return 1 if report.failed else 0


def _discover_openreview_link(args) -> int:
    """`discover --openreview-link ID VENUE`: set a series' OpenReview link."""
    from conference_agent.openreview_source import set_link

    row_id, venue = args.openreview_link
    try:
        value = set_link(row_id, venue, db_url=args.db)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(f"{row_id}: OpenReview link set to {value}.")
    return 0


def _discover_guidelines(args) -> int:
    """`discover --guidelines`: research the submission guidelines columns."""
    from conference_agent.config import GUIDELINES_BATCH_SIZE, GUIDELINES_MAX_PER_RUN
    from conference_agent.database import guidelines_targets, record_guidelines
    from conference_agent.discover import research_guidelines

    ids = None
    if args.conference_name or args.size or args.subcategory or args.category:
        errors: list[str] = []
        matched = _discover_targets(args, errors)
        if errors:
            for message in errors:
                print(f"Error: {message}", file=sys.stderr)
            return 1
        ids = [conf.id for conf in matched]
    force = args.guidelines == "all"
    targets = guidelines_targets(db_url=args.db, ids=ids, force=force)
    if not force and len(targets) > GUIDELINES_MAX_PER_RUN:
        print(f"{len(targets) - GUIDELINES_MAX_PER_RUN} series deferred to the next run.")
        targets = targets[:GUIDELINES_MAX_PER_RUN]
    if not targets:
        print("No series with a deadline ahead is due for a guidelines check.")
        return 0
    print(f"Researching submission guidelines for {len(targets)} series.")
    updated = failed = 0
    for start in range(0, len(targets), GUIDELINES_BATCH_SIZE):
        batch = targets[start:start + GUIDELINES_BATCH_SIZE]
        print("Researching: " + ", ".join(_label(c) for c in batch))
        try:
            found = research_guidelines(batch, backend=args.backend, model=args.model)
        except BackendUnavailableError:
            raise  # a setup problem fails every batch alike
        except RuntimeError as exc:
            # Leave the batch unstamped so the next run retries it.
            print(f"Error: {exc}", file=sys.stderr)
            failed += len(batch)
            continue
        updated += record_guidelines(found, [c.id for c in batch], db_url=args.db)
    print(f"Updated the guidelines of {updated} series; {failed} failed (retried next run).")
    return 1 if failed else 0


def _discover_registration(args) -> int:
    """`discover --registration`: research the upcoming registration dates."""
    from conference_agent.config import REGISTRATION_BATCH_SIZE, REGISTRATION_MAX_PER_RUN
    from conference_agent.database import record_registration, registration_targets
    from conference_agent.discover import research_registration

    ids = None
    if args.conference_name or args.size or args.subcategory or args.category:
        errors: list[str] = []
        matched = _discover_targets(args, errors)
        if errors:
            for message in errors:
                print(f"Error: {message}", file=sys.stderr)
            return 1
        ids = [conf.id for conf in matched]
    force = args.registration == "all"
    targets = registration_targets(db_url=args.db, ids=ids, force=force)
    if not force and len(targets) > REGISTRATION_MAX_PER_RUN:
        print(f"{len(targets) - REGISTRATION_MAX_PER_RUN} series deferred to the next run.")
        targets = targets[:REGISTRATION_MAX_PER_RUN]
    if not targets:
        print("No series with a date ahead is due for a registration check.")
        return 0
    print(f"Researching registration dates for {len(targets)} series.")
    updated = failed = 0
    for start in range(0, len(targets), REGISTRATION_BATCH_SIZE):
        batch = targets[start:start + REGISTRATION_BATCH_SIZE]
        print("Researching: " + ", ".join(_label(c) for c in batch), flush=True)
        try:
            found = research_registration(batch, backend=args.backend, model=args.model)
        except BackendUnavailableError:
            raise  # a setup problem fails every batch alike
        except RuntimeError as exc:
            # Leave the batch unstamped so the next run retries it.
            print(f"Error: {exc}", file=sys.stderr)
            failed += len(batch)
            continue
        updated += record_registration(found, [c.id for c in batch], db_url=args.db)
    print(f"Updated the registration of {updated} series; {failed} failed (retried next run).")
    return 1 if failed else 0


def _discover_history(args) -> int:
    """`discover --history`: research the earlier editions for the Past columns."""
    from conference_agent.config import HISTORY_BATCH_SIZE, HISTORY_MAX_PER_RUN
    from conference_agent.database import history_targets, record_history
    from conference_agent.discover import research_history

    ids = None
    if args.conference_name or args.size or args.subcategory or args.category:
        errors: list[str] = []
        matched = _discover_targets(args, errors)
        if errors:
            for message in errors:
                print(f"Error: {message}", file=sys.stderr)
            return 1
        ids = [conf.id for conf in matched]
    force = args.history == "all"
    targets = history_targets(db_url=args.db, ids=ids, force=force)
    if not force and len(targets) > HISTORY_MAX_PER_RUN:
        print(f"{len(targets) - HISTORY_MAX_PER_RUN} series deferred to the next run.")
        targets = targets[:HISTORY_MAX_PER_RUN]
    if not targets:
        print("No series is due for a past-editions check.")
        return 0
    print(f"Researching past editions for {len(targets)} series.")
    updated = failed = 0
    for start in range(0, len(targets), HISTORY_BATCH_SIZE):
        batch = targets[start:start + HISTORY_BATCH_SIZE]
        print("Researching: " + ", ".join(_label(c) for c in batch), flush=True)
        try:
            found = research_history(batch, backend=args.backend, model=args.model)
        except BackendUnavailableError:
            raise  # a setup problem fails every batch alike
        except RuntimeError as exc:
            # Leave the batch unstamped so the next run retries it.
            print(f"Error: {exc}", file=sys.stderr)
            failed += len(batch)
            continue
        updated += record_history(found, [c.id for c in batch], db_url=args.db)
    print(f"Updated the past editions of {updated} series; {failed} failed (retried next run).")
    return 1 if failed else 0


def _cmd_discover(args) -> int:
    import os

    from conference_agent.database import (
        apply_refreshed_conferences,
        attendance_hints_for,
        known_attendance_sources,
        query_conferences,
        upsert_conferences,
    )
    from conference_agent.discover import discover_conferences, refresh_conferences

    if args.options:
        _print_discover_options(args.db)
        return 0

    if args.airports:
        return _discover_airports(args)

    if args.openreview_link:
        return _discover_openreview_link(args)

    if args.openreview:
        return _discover_openreview(args)

    if args.backend == "api" and not os.environ.get(ANTHROPIC_API_KEY_ENV):
        print(
            f"Error: --backend api requires {ANTHROPIC_API_KEY_ENV} to be set.",
            file=sys.stderr,
        )
        return 1

    if args.guidelines:
        return _discover_guidelines(args)

    if args.registration:
        return _discover_registration(args)
    if args.history:
        return _discover_history(args)

    conferences: list = []
    written = 0
    if args.conference_name or args.size:
        # Re-check mode: only stored series matching every filter, in batches.
        from conference_agent.config import WATCH_BATCH_SIZE

        errors: list[str] = []
        targets = _discover_targets(args, errors)
        if errors:
            for message in errors:
                print(f"Error: {message}", file=sys.stderr)
            return 1
        if not targets:
            print("No stored conferences match those filters.")
            return 0
        print(f"Re-checking {len(targets)} stored conference(s).")
        hints = known_attendance_sources(db_url=args.db)
        for start in range(0, len(targets), WATCH_BATCH_SIZE):
            batch = targets[start:start + WATCH_BATCH_SIZE]
            print("Researching: " + ", ".join(_label(c) for c in batch))
            found = refresh_conferences(
                batch, backend=args.backend, model=args.model,
                attendance_hints=attendance_hints_for(batch, hints),
            )
            written += apply_refreshed_conferences(found, db_url=args.db)
            conferences.extend(found)
        print(f"Re-checked and updated {written} conference(s).")
    else:
        # Survey mode: one agent run per field, stored as each finishes.
        fields = _discover_survey_fields(args)
        if not fields:
            print("No subcategories match those filters.")
            return 0
        print(f"Surveying {len(fields)} subcategor{'y' if len(fields) == 1 else 'ies'}.")
        known = query_conferences(db_url=args.db)
        for field in fields:
            # Feed prior attendance sources back in so a refresh re-checks them first.
            hints = known_attendance_sources(db_url=args.db, subcategories=[field])
            found = discover_conferences(
                subcategories=[field], backend=args.backend, model=args.model,
                attendance_hints=hints, known=known,
            )
            count = upsert_conferences(found, db_url=args.db)
            print(f"{field}: stored {count} conference(s)")
            written += count
            conferences.extend(found)
        print(f"Discovered and stored {written} conference(s).")

    if args.email:
        from conference_agent.notify import notify_refresh

        sent = notify_refresh(conferences, written)
        print("Summary email sent." if sent else "Email skipped (SMTP not configured).")
    return 0


def _rows_to_records(rows: list, source: str) -> list[dict]:
    """Convert raw CSV/JSON row dicts into storage records, one per conference."""
    records = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ValueError(f"{source} entry {index} is not an object.")
        present = {k: v for k, v in row.items() if v not in (None, "", [])}
        record = _build_record(present)
        if not record.get("name"):
            raise ValueError(f"{source} entry {index} has no 'conference_name' value.")
        records.append(record)
    return records


def _load_add_records(args) -> list[dict]:
    """Collect the conference record(s) for `add` from --csv, --json, or the flags.

    All three paths share the table's column vocabulary (see :data:`_SCALAR_FIELDS`)
    and route through :func:`_build_record`, so a CSV header, a JSON key, and a
    flag with the same name behave identically.
    """
    if args.csv and args.json_path:
        raise ValueError("Pass either --csv or --json, not both.")

    if args.csv:
        import csv

        with open(args.csv, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        return _rows_to_records(rows, "CSV row")

    if args.json_path:
        import json

        with open(args.json_path, encoding="utf-8") as fh:
            payload = json.load(fh)
        if isinstance(payload, dict):
            payload = [payload]
        if not isinstance(payload, list):
            raise ValueError("--json must hold a record object or a list of them.")
        return _rows_to_records(payload, "JSON record")

    if not (args.conference or args.conference_name):
        raise ValueError("--conference-name is required when not using --csv or --json.")
    # Flag values, keyed by their table-facing column name. The scalar flags are
    # generated from the registry, so reading them back from the registry keeps
    # the two ends in step automatically.
    fields = {
        "conference": args.conference,  # legacy shorthand
        "subcategory": args.subcategory,
        "category": args.category,
        "format": args.format,
        "conference_dates": args.conference_dates,
        "prior_conference_dates": args.prior_conference_dates,
        "deadline_extensions": args.deadline_extensions,
        "past_deadlines": args.past_deadlines,
        "past_editions": args.past_editions,
    }
    for spec in _SCALAR_FIELDS:
        fields[spec.column] = getattr(args, spec.column)
    return [_build_record({k: v for k, v in fields.items() if v not in (None, "")})]


def _warn_new_subcategories(records: list[dict], db_url: str) -> None:
    """Warn (without failing) when a record introduces an unfamiliar subcategory tag.

    Subcategory is the one free-form categorical column, so a typo would silently
    create a new tag. Compare each tag against the tags already in the table and
    flag any newcomer on stderr.
    """
    from conference_agent.database import _record_subcategory, distinct_subcategories
    from conference_agent.models import normalize_subcategories

    known = distinct_subcategories(db_url)
    flagged: list[str] = []
    for record in records:
        for tag in normalize_subcategories(_record_subcategory(record)):
            if tag not in known and tag not in flagged:
                flagged.append(tag)
    for tag in flagged:
        print(
            f"Warning: '{tag}' is a new subcategory not used by any existing "
            "conference; adding it anyway.",
            file=sys.stderr,
        )


def _label(conf) -> str:
    """A conference as the table shows it: "ACRONYM — Name", or just the name."""
    if not conf.acronym or conf.acronym.strip().lower() == conf.name.strip().lower():
        return conf.name
    return f"{conf.acronym} — {conf.name}"


def _match_names(records: list[dict], db_url: str) -> list:
    """Each record's existing conference (matched by name id), or ``None``."""
    from conference_agent.database import query_conferences
    from conference_agent.models import name_id

    by_id = {conf.id: conf for conf in query_conferences(db_url=db_url)}
    return [by_id.get(name_id(record["name"])) for record in records]


def _require_names(records: list[dict], errors: list[str]) -> None:
    """Every record needs a conference name, the field entries are indexed by."""
    from conference_agent.models import name_id

    seen: set[str] = set()
    for index, record in enumerate(records, start=1):
        name = " ".join(str(record.get("name") or "").split())
        if not name_id(name):
            errors.append(
                f"conference {index} has no conference_name with a letter or digit "
                "(entries are indexed by it)."
            )
            continue
        record["name"] = name
        if name_id(name) in seen:
            errors.append(f"'{name}' appears more than once in the input.")
        seen.add(name_id(name))


_URL_FIELDS = ("url", "attendance_source")
_DATE_RANGES = (
    ("conference_dates", "upcoming_start_date", "upcoming_end_date"),
    ("prior_conference_dates", "prior_start_date", "prior_end_date"),
)
_MIN_ATTENDANCE_YEAR = 1900


def _check_values(records: list[dict], matches: list, errors: list[str]) -> None:
    """Reject malformed URLs, reversed date ranges, and out-of-range numbers.

    ``matches`` holds each record's stored conference (or ``None``), so an update
    that supplies only one end of a date range is checked against the other end
    already on file.
    """
    from urllib.parse import urlparse

    from conference_agent.database import (
        EXTENSION_RETENTION_YEARS,
        _coerce_date,
        extension_cutoff,
    )

    for record, match in zip(records, matches):
        name = record["name"]
        for field in _URL_FIELDS:
            value = str(record.get(field) or "").strip()
            if not value:
                continue
            # A bare domain ("rsna.org/meeting") is fine: the table adds https://.
            has_scheme = "://" in value
            parsed = urlparse(value if has_scheme else "https://" + value)
            host = parsed.hostname or ""
            if (
                parsed.scheme not in ("http", "https")
                or "." not in host.strip(".")
                or any(c.isspace() for c in value)
            ):
                errors.append(
                    f"'{name}': {field} '{value}' is not an http(s) URL "
                    "(e.g. https://www.rsna.org or rsna.org)."
                )

        for column, start_field, end_field in _DATE_RANGES:
            try:
                start = _coerce_date(record.get(start_field))
                end = _coerce_date(record.get(end_field))
            except ValueError:
                continue  # not a date at all; reported when the record is written
            if match is not None:
                start = start or getattr(match, start_field)
                end = end or getattr(match, end_field)
            if start and end and end < start:
                errors.append(f"'{name}': {column} ends ({end}) before it starts ({start}).")

        for field, normalize in (("ccf_rank", normalize_ccf_rank), ("core_rank", normalize_core_rank)):
            value = record.get(field)
            if value in (None, ""):
                continue
            try:
                normalize(value)
            except ValueError as exc:
                errors.append(f"'{name}': {exc}.")

        if record.get("archival") not in (None, ""):
            try:
                normalize_archival(record["archival"])
            except ValueError as exc:
                errors.append(f"'{name}': {exc}.")

        for kind, original, extended in record.get("deadline_extensions") or []:
            if extended < extension_cutoff():
                errors.append(
                    f"'{name}': the {kind.replace('_', ' ')} extension to {extended} is "
                    f"more than {EXTENSION_RETENTION_YEARS} years old (not kept)."
                )

        for start, end, _loc in record.get("past_editions") or []:
            if (end or start) > date.today():
                errors.append(
                    f"'{name}': the past edition starting {start} has not happened "
                    "yet (enter it as conference_dates)."
                )

        for kind, when in record.get("past_deadlines") or []:
            if when > date.today():
                errors.append(
                    f"'{name}': the past {kind.replace('_', ' ')} deadline {when} is "
                    "after today (enter an upcoming deadline as abstract_due, "
                    "late_abstract_due, paper_due, or decision_due)."
                )

        if record.get("acceptance_rates") not in (None, "", []):
            try:
                parse_acceptance_rates(record["acceptance_rates"])
            except ValueError as exc:
                errors.append(f"'{name}': {exc}.")

        for field, low, high in (
            ("attendance", 1, None),
            ("attendance_year", _MIN_ATTENDANCE_YEAR, date.today().year),
        ):
            value = record.get(field)
            if value in (None, ""):
                continue
            try:
                number = int(str(value).strip())
            except ValueError:
                errors.append(f"'{name}': {field} '{value}' is not a whole number.")
                continue
            if number < low or (high is not None and number > high):
                bounds = f"between {low} and {high}" if high is not None else f"at least {low}"
                errors.append(f"'{name}': {field} {number} must be {bounds}.")


def _report(errors: list[str]) -> int:
    for message in errors:
        print(f"Error: {message}", file=sys.stderr)
    print("Nothing was written.", file=sys.stderr)
    return 1


def _cmd_add(args) -> int:
    if args.fields:
        return _print_fields(as_json=args.fields == "json")
    if args.overwrite and not args.update:
        print("Error: --overwrite applies only with --update.", file=sys.stderr)
        return 1

    try:
        records = _load_add_records(args)
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    if not records:
        print("No conference records to add.", file=sys.stderr)
        return 1

    errors: list[str] = []
    _require_names(records, errors)
    pin = _resolve_pins(args.pin, errors)
    unpin = _resolve_pins(args.unpin, errors)
    if set(pin) & set(unpin):
        errors.append("a field cannot be both pinned and unpinned.")
    if errors:
        return _report(errors)
    code = _update_existing(records, args) if args.update else _add_new(records, args)
    if code == 0 and (pin or unpin):
        _apply_pins(records, pin, unpin, args.db)
    return code


def _apply_pins(records: list[dict], pin: list[str], unpin: list[str], db_url: str) -> None:
    """Pin / unpin the written records' fields (by their current, possibly new, name)."""
    from conference_agent.database import set_pins
    from conference_agent.models import name_id

    for record in records:
        name = " ".join(str(record.get("new_name") or "").split()) or record["name"]
        pinned = set_pins(name_id(name), pin=pin, unpin=unpin, db_url=db_url)
        print(f"Pinned for '{name}': {', '.join(pinned) or 'none'}.")


def _add_new(records: list[dict], args) -> int:
    """Insert conferences whose names do not exist yet; any conflict aborts all."""
    from conference_agent.database import merge_records, release_ids
    from conference_agent.models import name_id

    errors: list[str] = []
    matches = _match_names(records, args.db)
    _check_values(records, [None] * len(records), errors)
    for record, match in zip(records, matches):
        name = record["name"]
        if match is not None:
            errors.append(f"'{name}' already exists; use `add --update` to change it.")
        if record.get("new_name"):
            errors.append(f"'{name}': --new-conference-name applies only with --update.")
    if errors:
        return _report(errors)

    for record in records:
        # A series without an acronym is stored with acronym == name, which the
        # table renders as the name alone.
        record["acronym"] = (record.get("acronym") or record["name"]).strip()
        record["id"] = name_id(record["name"])
    # A name a renamed series once had is free again: drop its alias so the new
    # series is not routed to the renamed one.
    release_ids([r["id"] for r in records], db_url=args.db)
    _warn_new_subcategories(records, args.db)
    written = merge_records(records, db_url=args.db)
    print(f"Added {written} conference(s).")
    return 0


def _update_existing(records: list[dict], args) -> int:
    """Update conferences matched by name; an unknown name aborts all."""
    from conference_agent.database import (
        merge_records,
        rename_conference,
        set_acronym,
        upsert_conferences,
    )
    from conference_agent.models import name_id

    errors: list[str] = []
    matches = _match_names(records, args.db)
    taken = {name_id(r["name"]) for r in records}
    for record, match in zip(records, matches):
        if match is None:
            errors.append(
                f"'{record['name']}' does not exist; run `add` without --update to add it."
            )
        new_name = " ".join(str(record.get("new_name") or "").split())
        if new_name:
            new_id = name_id(new_name)
            if not new_id:
                errors.append(f"--new-conference-name '{new_name}' has no letter or digit.")
            elif match is not None and new_id != match.id and (
                new_id in taken or _match_names([{"name": new_name}], args.db)[0] is not None
            ):
                errors.append(f"cannot rename to '{new_name}': that name is already in use.")
            taken.add(new_id)
    # With --overwrite the stored row is replaced, so only the record's own dates count.
    _check_values(records, [None] * len(records) if args.overwrite else matches, errors)
    if errors:
        return _report(errors)

    _warn_new_subcategories(records, args.db)
    for record, match in zip(records, matches):
        record.pop("id", None)
        # The stored spelling of the name is kept (renaming is --new-conference-name).
        record["name"] = match.name
        acronym = (record.get("acronym") or "").strip()
        if acronym and acronym != match.acronym:
            set_acronym(match.id, acronym, db_url=args.db)
        record["acronym"] = acronym or match.acronym

    if args.overwrite:
        from pydantic import ValidationError

        from conference_agent.models import Conference

        conferences = []
        for record in records:
            data = {k: v for k, v in record.items() if k != "new_name"}
            try:
                conferences.append(Conference(**data))
            except ValidationError as exc:
                print(f"Error: cannot build conference {record['name']}: {exc}", file=sys.stderr)
                return 1
        written = upsert_conferences(conferences, db_url=args.db, manual=True)
        # The model carries no extension or past-deadline history; add any
        # entered entries.
        merge_records(
            [
                {
                    "id": match.id,
                    "deadline_extensions": record.get("deadline_extensions"),
                    "past_deadlines": record.get("past_deadlines"),
                    "past_editions": record.get("past_editions"),
                }
                for record, match in zip(records, matches)
                if record.get("deadline_extensions") or record.get("past_deadlines")
                or record.get("past_editions")
            ],
            db_url=args.db,
        )
        print(f"Overwrote {written} conference row(s).")
    else:
        for record, match in zip(records, matches):
            record["id"] = match.id
        written = merge_records(records, db_url=args.db)
        print(f"Updated {written} conference(s).")

    for record, match in zip(records, matches):
        new_name = " ".join(str(record.get("new_name") or "").split())
        if new_name and new_name != match.name:
            new_id = rename_conference(match.id, new_name, db_url=args.db)
            print(f"Renamed '{match.name}' to '{new_name}' (id {new_id}).")
    return 0


def _delete_named(names: list[str], db_url: str, assume_yes: bool) -> int:
    """Delete conferences by name after confirmation; an unknown name aborts all."""
    from conference_agent.database import delete_conferences

    matches = _match_names([{"name": n} for n in names], db_url)
    errors = [f"'{name}' does not exist." for name, m in zip(names, matches) if m is None]
    if errors:
        return _report(errors)

    if not assume_yes:
        for match in matches:
            print(f"  {_label(match)}")
        try:
            reply = input(f"Delete {len(matches)} conference(s)? [y/N] ")
        except EOFError:
            reply = ""
        if reply.strip().lower() not in ("y", "yes"):
            print("Nothing deleted (pass --yes to skip this prompt).", file=sys.stderr)
            return 1
    removed = delete_conferences([m.id for m in matches], db_url=db_url)
    print(f"Deleted {removed} conference(s).")
    return 0


def _cmd_delete(args) -> int:
    name = args.conference_name.strip()
    if not name:
        print("Error: --conference-name must be non-empty.", file=sys.stderr)
        return 1
    return _delete_named([name], args.db, args.yes)


# Fields the table shows but `add` never accepts: they are derived on write from
# the inputs above, so setting them by hand is impossible by design.
_DERIVED_FIELDS = (
    ("size", "Derived from attendance (models.size_for_attendance)"),
    ("acceptance_rate", "Derived from acceptance_rates (the most recent year's rate, in percent)"),
    ("abstract_month", "Derived from abstract_due (upcoming, else prior)"),
    ("late_abstract_month", "Derived from late_abstract_due (upcoming, else prior)"),
    ("paper_month", "Derived from paper_due (upcoming, else prior)"),
    ("conference_month", "Derived from conference_dates (upcoming, else prior)"),
    (
        "airports",
        "Looked up from the location by `conference-agent discover --airports` "
        "(again whenever the location changes)",
    ),
)

# Input fields with no web-table column of their own, and where (if anywhere)
# their value surfaces on the site. Every other input field is its own column.
_NOT_DISPLAYED = {
    "conference_acronym": "integrated into Conference",
    "conference_name": "integrated into Conference",
    "new_conference_name": "renames the Conference entry",
    "url": "integrated into Conference (as its link)",
    "attendance_year": "integrated into Attendance, e.g. 45,000 (2025)",
    "attendance_source": "stored for provenance only",
    "notes": "stored only",
    "abstract_time": "integrated into Deadline time",
    "abstract_timezone": "integrated into Deadline time",
    "late_abstract_time": "integrated into Deadline time",
    "late_abstract_timezone": "integrated into Deadline time",
    "paper_time": "integrated into Deadline time",
    "paper_timezone": "integrated into Deadline time",
    "prior_abstract_due": "integrated into Past abstract due",
    "prior_late_abstract_due": "integrated into Past late abstract due",
    "prior_paper_due": "integrated into Past paper due",
    "prior_decision_due": "integrated into Past decision",
    "past_deadlines": (
        "integrated into Past abstract / Past late abstract / Past paper due / Past decision"
        " (most recent first)"
    ),
    "past_editions": (
        "integrated into Past conference dates / Past locations (most recent first)"
    ),
    "prior_registration": "integrated into Registration (shown when no upcoming value)",
    "prior_location": "integrated into Location (shown in orange when no upcoming value)",
    "prior_cost": "integrated into Cost (shown in orange when no upcoming value)",
    "stable_location": "integrated into Location (a prior location is not marked as past)",
    "prior_conference_dates": (
        "integrated into Conference dates (shown when no upcoming dates)"
    ),
    "deadline_extensions": (
        "a ⏩ after a deadline with a past extension (history on hover), and a"
        " superscript + when the date shown is itself an extended deadline"
    ),
}

# How each field kind is written on the command line / in a file.
_KIND_VALUE = {
    "text": "text",
    "date": "YYYY-MM-DD",
    "int": "integer",
    "enum": "one of: " + ", ".join(o.value for o in RemoteOption),
    "bool": "true or false",
    "tags": "one or more tags (space-separated as a flag, comma-separated in a cell)",
    "dates": "START [END], both YYYY-MM-DD",
    "extensions": (
        "TYPE ORIGINAL EXTENDED per entry (a repeated flag; ';'-separated in a "
        "cell; {type, original, extended} objects in JSON)"
    ),
    "past_deadlines": (
        "TYPE DATE per entry (a repeated flag; ';'-separated in a cell; "
        "{type, date} objects in JSON)"
    ),
    "past_editions": (
        "START [END] [LOCATION] per entry (a repeated flag; 'START | END | "
        "LOCATION' entries ';'-separated in a cell; {start, end, location} "
        "objects in JSON)"
    ),
}


def pin_targets() -> dict[str, list[str]]:
    """`add` field name -> the stored columns pinning it locks.

    The stored column names are accepted too. Identity fields are not pinnable:
    discovery never renames a series.
    """
    from conference_agent.database import PINNABLE_FIELDS

    targets: dict[str, list[str]] = {f: [f] for f in PINNABLE_FIELDS}
    for spec in _field_specs():
        columns = [c.strip() for c in spec.field.split("+")]
        if spec.column == "deadline_time":
            columns = [f for f in PINNABLE_FIELDS if f.endswith(("_time", "_timezone"))]
        if all(c in PINNABLE_FIELDS for c in columns):
            targets[spec.column] = columns
    return targets


def _resolve_pins(names, errors: list[str]) -> list[str]:
    """Stored columns for the `--pin` / `--unpin` names (unknown ones are errors)."""
    targets = pin_targets()
    out: list[str] = []
    for name in names or []:
        columns = targets.get(name.strip().lower().replace("-", "_"))
        if columns is None:
            errors.append(f"cannot pin '{name}'; pinnable fields: {', '.join(sorted(targets))}.")
        else:
            out.extend(c for c in columns if c not in out)
    return out


def _field_specs() -> list[_Field]:
    """The `add` input fields in display order (identity, composites, the rest)."""
    return list(_SCALAR_FIELDS[:2]) + list(_COMPOSITE_FIELDS) + list(_SCALAR_FIELDS[2:])


def add_field_schema() -> dict:
    """The `add` input vocabulary as JSON-friendly data.

    Printed by ``conference-agent add --fields json`` and exported by
    ``scripts/build_static.py`` for the website's "Add a conference" form, whose
    submissions are ``--json`` records keyed by these names.
    """
    from conference_agent.deadline_time import TIMEZONES

    return {
        "fields": [
            {
                "name": f.column,
                "flag": _flag_for(f.column),
                "kind": f.kind,
                "value": (
                    "one of: " + ", ".join(f.enum_choices)
                    if f.kind == "enum" else _KIND_VALUE[f.kind]
                ),
                **({"choices": f.enum_choices} if f.kind == "enum" else {}),
                "stored_as": f.field,
                # One of the two identity fields is required per row.
                "required": f.column in ("conference_acronym", "conference_name"),
                "description": f.help,
                "website": _NOT_DISPLAYED.get(f.column, "own column"),
            }
            for f in _field_specs()
        ],
        "derived": [{"name": n, "description": d} for n, d in _DERIVED_FIELDS],
        "remote_options": [o.value for o in RemoteOption],
        "formats": list(CONFERENCE_FORMATS),
        "timezones": list(TIMEZONES),
        # The suggested categories, offered in the form's Category dropdown.
        "categories": list(CATEGORIES),
    }


def _print_fields(as_json: bool) -> int:
    """Print the input vocabulary shared by --flag, --csv header, and --json key."""
    specs = _field_specs()

    if as_json:
        import json

        print(json.dumps(add_field_schema(), indent=2))
        return 0

    import shutil
    import textwrap

    width = min(shutil.get_terminal_size((100, 24)).columns, 100)
    bold, dim, reset = ("\033[1m", "\033[2m", "\033[0m") if sys.stdout.isatty() else ("",) * 3

    def entry(name: str, description: str, note: str = "") -> None:
        print(f"  {bold}{name}{reset}")
        for line in textwrap.wrap(description, width - 6):
            print(f"      {line}")
        if note:
            print(f"      {dim}Not displayed on website — {note}{reset}")
        print()

    print(
        "Fields accepted by `conference-agent add`. Each name works as a --flag "
        "(underscores\nbecome dashes), a --csv header column, or a --json record key.\n"
    )
    for f in specs:
        entry(f.column, f.help, _NOT_DISPLAYED.get(f.column, ""))
    print("Derived columns (never accepted as input; computed on write):\n")
    for name, description in _DERIVED_FIELDS:
        entry(name, description)
    return 0


def _lookup_values(rows: list[dict], column: str, sort: str) -> list:
    """The unique non-empty values of ``column`` across ``rows``, sorted."""
    values = set()
    for row in rows:
        value = row.get(column)
        if value is None or value == "":
            continue
        if column in _LOOKUP_TAG_COLUMNS:
            values.update(t.strip() for t in str(value).split(",") if t.strip())
        elif column in ("airports", "acceptance_rates", "edition_history") or column.endswith("_deadline_history"):
            values.update(t.strip() for t in str(value).split("\n") if t.strip())
        elif isinstance(value, bool):  # archival, stable_location: yes / no
            values.add("yes" if value else "no")
        else:
            values.add(value)
    if sort in ("alphabetical", "reversealphabetical"):
        key = lambda v: (str(v).casefold(), str(v))  # noqa: E731
    elif column == "size":
        key = lambda v: (_SIZE_ORDER.get(v, len(_SIZE_ORDER)), str(v))  # noqa: E731
    else:
        key = lambda v: (  # noqa: E731
            (0, v, "") if isinstance(v, (int, float)) else (1, 0, str(v).casefold())
        )
    return sorted(values, key=key, reverse=sort in ("reversealphabetical", "decreasing"))


def _cmd_lookup(args) -> int:
    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from conference_agent.database import ConferenceRow, get_engine
    from conference_agent.refresh import is_retired
    from conference_agent.web.search import QueryError, build_filter, keyword_search

    columns = list(dict.fromkeys(args.columns or _LOOKUP_COLUMNS))
    unknown = [c for c in columns if c not in _LOOKUP_COLUMNS]
    if unknown:
        print(
            f"Error: unknown column(s): {', '.join(unknown)}. "
            f"Valid columns: {', '.join(_LOOKUP_COLUMNS)}",
            file=sys.stderr,
        )
        return 1

    def to_dicts(stmt) -> list[dict]:
        today = date.today()
        with Session(get_engine(args.db)) as session:
            return [
                {col: getattr(r, col) for col in RESULT_COLUMNS}
                | {
                    col: getattr(r, f"upcoming_{col}") or getattr(r, f"prior_{col}")
                    for col in _LOOKUP_DISPLAYED
                }
                for r in session.scalars(stmt)
                if args.include_retired or not is_retired(r, today)
            ]

    # Same flow as the website's search box: the exact boolean query first, and
    # the keyword ranking when it matches nothing or does not parse.
    query = args.query or ""
    query_error = None
    rows: list[dict] = []
    try:
        clause = build_filter(query)
        stmt = select(ConferenceRow)
        rows = to_dicts(stmt if clause is None else stmt.where(clause))
    except QueryError as exc:
        query_error = str(exc)
    if not rows and query.strip():
        rows = keyword_search(query, to_dicts(select(ConferenceRow)))
        if rows:
            why = f"Not a valid boolean query ({query_error})" if query_error else "No exact matches"
            print(f"{why}; using the keyword match.", file=sys.stderr)
    if not rows:
        print(f"Query error: {query_error}" if query_error else "No matching conferences.", file=sys.stderr)
        return 1 if query_error else 0

    for i, column in enumerate(columns):
        values = _lookup_values(rows, column, args.sort)
        if len(columns) > 1:
            if i:
                print()
            print(f"{column}:")
        for value in values:
            text = value.isoformat() if hasattr(value, "isoformat") else str(value)
            print(f"  {text}" if len(columns) > 1 else text)
    return 0


def _cmd_info(args) -> int:
    from sqlalchemy import func, select
    from sqlalchemy.orm import Session

    from conference_agent.database import ConferenceRow, get_engine, resolve_row

    columns = list(dict.fromkeys(args.columns or _LOOKUP_COLUMNS))
    unknown = [c for c in columns if c not in _LOOKUP_COLUMNS]
    if unknown:
        print(
            f"Error: unknown column(s): {', '.join(unknown)}. "
            f"Valid columns: {', '.join(_LOOKUP_COLUMNS)}",
            file=sys.stderr,
        )
        return 1

    key = args.identifier.strip()
    with Session(get_engine(args.db)) as session:
        row = resolve_row(session, key) or resolve_row(session, name_id(key))
        if row is None:
            matches = list(
                session.scalars(
                    select(ConferenceRow)
                    .where(func.lower(ConferenceRow.acronym) == key.lower())
                    .order_by(ConferenceRow.id)
                )
            )
            if not matches:
                print(
                    f"Error: no conference with id or acronym {key!r} "
                    "(list ids with `conference-agent lookup --columns id`).",
                    file=sys.stderr,
                )
                return 1
            if len(matches) > 1:
                print(
                    f"Error: acronym {key!r} matches {len(matches)} conferences. "
                    "Specify one by id:",
                    file=sys.stderr,
                )
                for m in matches:
                    print(f"  {m.id}  ({m.name})", file=sys.stderr)
                print(
                    f"Rerun, e.g.: conference-agent info {matches[0].id}", file=sys.stderr
                )
                return 1
            row = matches[0]
        values = {col: getattr(row, col) for col in RESULT_COLUMNS} | {
            col: getattr(row, f"upcoming_{col}") or getattr(row, f"prior_{col}")
            for col in _LOOKUP_DISPLAYED
        }
        record = row_to_dict(row) if args.json and not args.columns else None

    if args.json:
        import json

        if record is None:  # only the named columns
            record = {
                col: value.isoformat() if hasattr(value, "isoformat") else value
                for col, value in ((c, values[c]) for c in columns)
            }
        print(json.dumps(record, ensure_ascii=False, indent=1))
        return 0

    def text(value) -> str:
        if value is None or value == "":
            return ""
        if isinstance(value, bool):  # archival, stable_location: as the table shows them
            return "yes" if value else "no"
        return value.isoformat() if hasattr(value, "isoformat") else str(value)

    if len(columns) == 1 and args.columns:
        print(text(values[columns[0]]))
        return 0
    for column in columns:
        value = text(values[column])
        if "\n" in value:
            print(f"{column}:")
            for line in value.split("\n"):
                print(f"  {line}")
        else:
            print(f"{column}: {value}")
    return 0


def _check_local_database(args: argparse.Namespace) -> Optional[str]:
    """Prepare a local SQLite ``--db`` file, or explain why it cannot be used.

    The default URL is relative to the working directory, so a pip-installed
    CLI run elsewhere has no ``data/`` folder: SQLite would fail with an opaque
    "unable to open database file". `add` (which may start a new database) gets
    the folder created; the other commands need existing rows, so a missing
    folder is reported instead of creating an empty database in a new one.
    """
    from sqlalchemy.engine import make_url

    try:
        url = make_url(args.db)
    except Exception:
        return f"invalid --db URL {args.db!r}"
    if url.get_backend_name() != "sqlite" or url.database in (None, "", ":memory:"):
        return None
    path = Path(url.database)
    if path.parent.is_dir():
        return None
    if args.command == "add":
        path.parent.mkdir(parents=True, exist_ok=True)
        return None
    hint = (
        "omit --local to read the live site, or pass --db"
        if args.command in _READ_COMMANDS
        else "pass --db (or set CONFERENCE_DATABASE_URL), or create one with `conference-agent add`"
    )
    return f"no local database at {path.resolve()}; {hint}."


def _maintainer_command_requested(argv: Optional[Sequence[str]]) -> Optional[str]:
    """Return the maintainer command named in ``argv``, if any."""
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--db")
    pre.add_argument("command", nargs="?")
    known, _ = pre.parse_known_args(argv)
    return known.command if known.command in _MAINTAINER_COMMANDS else None


def main(argv: Optional[Sequence[str]] = None) -> int:
    if not is_development_install():
        command = _maintainer_command_requested(argv)
        if command:
            print(
                f"Error: `{command}` is a maintainer command, available only in a "
                "development install (git clone "
                "https://github.com/josephrich98/conference-agent, then "
                "pip install -e .); see DEVELOPMENT.md there.",
                file=sys.stderr,
            )
            return 2
    args = build_parser().parse_args(argv)
    if args.command in _READ_COMMANDS and args.db is None and not args.local:
        from conference_agent.live import LiveDataError, live_database_url

        if getattr(args, "include_retired", False):
            print(
                "Warning: the live site omits retired series; use --local to include them.",
                file=sys.stderr,
            )
        try:
            args.db = live_database_url(refresh=args.refresh)
        except LiveDataError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 1
    elif args.db is None:
        args.db = DEFAULT_DATABASE_URL
    error = _check_local_database(args)
    if error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    handlers = {
        "discover": _cmd_discover,
        "add": _cmd_add,
        "delete": _cmd_delete,
        "lookup": _cmd_lookup,
        "info": _cmd_info,
    }
    try:
        return handlers[args.command](args)
    except (NotImplementedError, BackendUnavailableError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
