"""Conference discovery agent.

Finds major conferences in a category via web search, then extracts the results
into typed ``Conference`` records using structured outputs. The flow is always
two-phase, which keeps each step simple and robust:

1. **Research** — an agentic loop with a web-search tool. The model searches the
   web for the leading conferences in each category and writes up what it found
   (names, dates, deadlines, cost, links).
2. **Extract** — a single tool-less call that turns that research text into a
   validated list of ``Conference`` objects via a JSON schema derived from the
   pydantic model.

Two interchangeable backends run that flow (chosen by ``backend``):

- ``"claude-code"`` (default) shells out to the local ``claude`` CLI in headless
  mode (``claude -p``). It authenticates through the user's Claude Code
  subscription -- the subprocess is run with ``ANTHROPIC_API_KEY`` removed from
  its environment so the CLI never falls back to the metered API -- which makes
  it the cheaper option when a subscription is available.
- ``"api"`` calls the Anthropic API directly via the ``anthropic`` SDK. It
  requires ``ANTHROPIC_API_KEY`` (and API credits) and is opt-in.

The model id for the API backend is centralized in
``conference_agent.config.ANTHROPIC_MODEL``; the CLI backend defaults to whatever
model Claude Code is configured to use unless ``model`` is given.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess  # only used to invoke the resolved local `claude` CLI  # nosec B404
from datetime import date
from typing import Iterable, List, Optional

from pydantic import BaseModel, Field, field_validator

from conference_agent.config import (
    ANTHROPIC_API_KEY_ENV,
    ANTHROPIC_MODEL,
)
from conference_agent.models import (
    CATEGORIES,
    REGISTRATION_FIELDS,
    Conference,
    RemoteOption,
    name_id,
    normalize_archival,
    normalize_categories,
    normalize_cost,
    normalize_formats,
    normalize_guidelines,
    normalize_registration,
    normalize_subcategories,
    parse_cost,
)

# Available discovery backends. ``claude-code`` is the default (cheaper when a
# Claude Code subscription is available); ``api`` uses the metered Anthropic API.
DISCOVERY_BACKENDS = ("claude-code", "api")
DEFAULT_BACKEND = "claude-code"

# Timeouts (seconds) for the headless ``claude`` CLI calls. Research runs a
# web-search loop and can take a while; extraction is a single tool-less call.
_CLI_RESEARCH_TIMEOUT = 600
_CLI_EXTRACT_TIMEOUT = 180

# Server-side web search tool (current version supports dynamic filtering).
_WEB_SEARCH_TOOL = {"type": "web_search_20260209", "name": "web_search"}

# Cap the server-side tool loop so a runaway search can't spin forever.
_MAX_CONTINUATIONS = 8

_RESEARCH_SYSTEM = """\
You are a research assistant that compiles a table of the major academic and \
professional conferences in a given field. Use web search to find authoritative, \
up-to-date information from official conference and society websites.

For each notable conference in the requested field, gather:
- acronym and full name
- the specific subcategory field(s) it belongs to -- a conference may span more
  than one (e.g. SPR is both radiology and pediatrics; MICCAI is both radiology
  and machine learning), so list every field that applies, comma-separated
- its broad category or categories, comma-separated, chosen from: {categories}
  (e.g. MICCAI is medicine, artificial intelligence); use another category only
  when none of these fits
- the most recent (prior) edition: abstract submission deadline, late abstract
  deadline (see below), full paper / manuscript deadline, acceptance decision
  (author notification) date, and the conference start and end dates
- the upcoming edition: abstract submission deadline, late abstract deadline,
  full paper / manuscript deadline, acceptance decision (author notification)
  date, and the conference start and end dates
- the host city / venue (location) of each edition, for the prior and the
  upcoming edition separately (prior_location / upcoming_location), and whether
  the conference is held in the same place every year (stable_location, e.g. RSNA
  is always at McCormick Place, Chicago)
- the official website URL
- the submission / presentation formats the conference accepts -- any of:
  abstract (a short abstract submission), paper (a full paper / manuscript),
  poster (a poster presentation), oral (an oral / podium presentation) -- listing
  every format that applies, comma-separated (most meetings take abstracts;
  proceedings venues such as NeurIPS or CVPR also take full papers; many accept
  both poster and oral presentations)
- whether it can be attended remotely (in-person, virtual, or hybrid)
- whether it is archival: accepted submissions are published in a citable
  proceedings volume or journal (archival: yes -- e.g. ACM / IEEE / USENIX
  proceedings, PMLR, the NeurIPS proceedings, or a medical meeting whose
  abstracts appear in a journal supplement), or the meeting publishes no
  proceedings, so the work may also be submitted elsewhere (archival: no -- many
  workshops and some biology meetings). Look for a "proceedings", "published
  in", or "non-archival" statement in the call; leave it unstated when the call
  does not say
- the registration cost of each edition (prior_cost / upcoming_cost) by tier:
  early bird, regular, late / onsite, trainee (student / resident / fellow), and
  virtual (online-only), each the actual figure(s) for an attending professional
  (e.g. "$1,095 member / $1,395 non-member"), not just "varies"; leave the
  upcoming cost blank until that edition's fees are published rather than
  repeating last year's
- the time of day and time zone at which each submission deadline closes: for the
  abstract, the late abstract, and the paper deadline separately (e.g. "11:59 PM ET"
  or "23:59 AoE") -- the zone is the part that matters. Read each from the call for
  abstracts / important dates page; several deadlines usually share one time, but
  report each one that is stated. Leave a deadline's time blank when the page does
  not state one -- do not guess
- the typical annual attendance (total number of attendees) of the most recent
  edition, as a plain integer; plus the year that figure describes and the source
  URL you took it from. Prefer an official figure; state the number only when you
  find a credible source, and leave it unstated rather than guessing.

Abstract and paper deadlines matter as much as the meeting dates: check each \
conference's "Call for Abstracts", "Submit", or "Important Dates" page and report \
the abstract submission deadline and the full paper / manuscript deadline for \
both the prior and the upcoming edition. Many series publish these on a separate \
page from the meeting dates, so search for them explicitly. State each deadline \
date you find; only say a deadline is unannounced after looking for it.

Many series publish TWO abstract deadlines for the same edition. When they do, \
report both: the earlier, primary one as the abstract deadline, and the later one \
as the LATE abstract deadline. Two shapes are common:
- a poster-only deadline after a talk-only main deadline (e.g. CSHL Biological \
  Data Science: "abstract deadline (consideration for a talk)" Aug 28, then \
  "abstracts for poster presentations accepted until" Oct 1)
- a late-breaking or late-poster round that opens after the main call closes \
  (e.g. ASHG late-breaking abstracts, ISMB and RECOMB late posters)
Never put the later date in the main abstract field: the main abstract deadline \
is always the earliest one the edition publishes, so a reader who meets it can \
submit through any route. Leave the late abstract deadline unstated when the \
edition publishes only one abstract deadline -- most do.

The acceptance decision date is when authors of the main submission round are \
told whether their work was accepted ("notification of acceptance", "author \
notification", "decisions released"). It is usually listed with the important \
dates. Report the main round's date; leave it unstated when the call does not \
give one, and never infer it from other dates.

The attendance figure is almost never on the conference home page, so search the \
web for it explicitly -- run queries like "<conference name> annual meeting \
attendance" or "<conference> <year> by the numbers" and follow the results off \
the official site. It usually appears in a post-meeting press release or wrap-up, \
an annual report, a "by the numbers" recap, an exhibitor/sponsor prospectus, or \
trade-press coverage (e.g. TSNN, Smart Meetings) rather than on the meeting's own \
landing page. Report the total attendee count for the most recent edition you can \
source, the year that figure describes, and the exact URL it came from. Give a \
number only when a source states it; do not estimate from venue size or registration \
fees, and leave it unstated if no credible figure turns up.
{attendance_hints}

Two cases recur and are easy to get wrong:
- A submission deadline that has already passed still belongs to the edition it \
  opened. If the meeting itself is still upcoming, its (already-closed) abstract \
  deadline is the UPCOMING edition's abstract deadline, not a prior-edition date.
- Most clinical / medical-society meetings (e.g. RSNA, ASCO, ACC) accept \
  ABSTRACTS only and have no separate full-paper / manuscript deadline. Record a \
  paper deadline only when the conference genuinely has a distinct manuscript or \
  full-paper submission deadline (common for CS / ML proceedings venues such as \
  NeurIPS or CVPR). Never copy the abstract deadline into the paper field, and \
  leave the paper deadline unstated when none exists.

Prefer official sources. If a date or fact is not announced yet, say so rather \
than guessing. Today's date matters: an edition whose dates have passed is \
"prior"; the next scheduled edition is "upcoming". When the upcoming edition is \
not yet announced, the prior edition's dates are still useful as a reference.

Cover the well-known conferences thoroughly, and be sure to include every \
conference in this list (search for each by name if needed):
{checklist}

The full name identifies a conference in the table, and two conferences can \
share an acronym. Report every listed conference under its full name exactly as \
written above -- do not expand, shorten, or re-word it, even when the official \
site styles it differently.

Write up what you find clearly, one conference at a time."""
# The suggested categories, filled in once (the prompt is .format()-ed per run).
_RESEARCH_SYSTEM = _RESEARCH_SYSTEM.replace("{categories}", ", ".join(CATEGORIES))

# The cost tiers (models.COST_TIERS), shared by the extraction prompt and the
# reformat pass (:func:`reformat_costs`).
_COST_FORMAT = """\
Each cost has one field per tier, "" for a tier the \
notes do not price:
- early_bird: the early-bird (earliest, lowest) rate.
- regular: the standard / advance rate, or the only rate when there are no \
time-based tiers.
- late: the late or onsite rate.
- trainee: the student / resident / fellow / trainee rate.
- virtual: the online-only / virtual rate.
- notes: almost always "". One short sentence only for something the tiers \
cannot say (e.g. "Free for residents of member programs"); never a list of \
other rate categories (industry, retired, allied health, day passes), \
workshops, taxes, or a restatement of the tiers.
Each priced tier is the rate for an attending professional (physician / \
scientist / full delegate), written with its currency symbol, member first then \
non-member when they differ: "$865 member / $1,175 non-member", or a single \
amount ("€710") when there is one rate, or "Free". Do not add qualifiers \
beyond member / non-member. Use the same wording every time."""

_EXTRACT_SYSTEM = """\
Convert the research notes into structured conference records. Use ISO dates \
(YYYY-MM-DD) for date fields. Use an empty string "" for any field the notes do \
not state; do not invent values. The subcategory field may list more than one \
field when a conference spans several (e.g. "radiology, machine learning"); \
separate the tags with commas. Capture every date the notes give: populate the \
abstract submission deadline, the late abstract deadline, and the full paper / \
manuscript deadline for both the prior and upcoming editions whenever the notes \
mention them, keeping each deadline with the correct edition. When the notes give \
two abstract deadlines for one edition (a poster-only deadline after a talk-only \
one, or a late-breaking / late-poster round), the EARLIER date is the abstract \
deadline and the later one is the late abstract deadline -- never the other way \
round. Leave the late abstract deadline "" when the notes give only one abstract \
deadline. A submission deadline that has already passed \
still belongs to the edition it opened; if the meeting itself is upcoming, keep \
its abstract deadline in the upcoming column. Set the paper deadline only when \
the notes give a distinct full-paper / manuscript deadline; leave it "" for \
abstract-only meetings rather than repeating the abstract deadline. The \
prior_decision_deadline / upcoming_decision_deadline fields are each edition's \
acceptance decision (author notification) date for the main submission round, \
or "" when the notes give none. The \
abstract_time / late_abstract_time / paper_time fields are the time of day each \
deadline closes, as 24-hour HH:MM (convert "11:59 PM" to "23:59"), and \
abstract_timezone / late_abstract_timezone / paper_timezone are the matching \
zones: use "AoE" (Anywhere on Earth, UTC-12), "UTC", a region code (ET, CT, MT, \
PT, CET, ...) -- the region code, not EST/EDT, since it covers daylight time -- or \
an IANA name such as "Asia/Shanghai"; "" when the notes give no time or zone for \
that deadline. The prior_location and upcoming_location fields are \
the host city / venue of each edition (e.g. "Chicago, IL" or "Vienna, \
Austria"); stable_location is "true" when the notes say the conference is held \
in the same place every year, otherwise "". The prior_cost and upcoming_cost \
fields are each edition's registration cost, split into tiers (described \
below). Keep each location and cost with the edition it belongs to. The attendance field must be a plain integer count of attendees \
(digits only, no commas or words) or "" if the notes give no figure; \
attendance_year is the four-digit year that figure describes (or ""); \
attendance_source is the URL the figure came from (or ""). The remote_option \
field must be "in-person", "virtual", "hybrid", or "" if unknown. The archival \
field is "yes" when the notes say accepted submissions are published in a \
citable proceedings volume or journal (including a journal abstract \
supplement), "no" when the notes say the meeting is non-archival or publishes \
no proceedings, and "" when the notes do not say. The formats \
field lists the submission/presentation formats the conference offers -- any of \
"abstract", "paper", "poster", "oral" -- comma-separated, or "" if the notes do \
not say; use "paper" only for a genuine full-paper / manuscript venue, not for an \
abstract-only meeting.

""" + _COST_FORMAT


class _ExtractedCost(BaseModel):
    """Registration cost tiers of one edition (see ``models.COST_TIERS``)."""

    early_bird: str = Field(default="", description="Early-bird rate, e.g. '$865 member / $1,175 non-member', or ''")
    regular: str = Field(default="", description="Standard / advance rate (or the only rate), or ''")
    late: str = Field(default="", description="Late / onsite rate, or ''")
    trainee: str = Field(default="", description="Student / resident / fellow rate, or ''")
    virtual: str = Field(default="", description="Online-only rate, or ''")
    notes: str = Field(default="", description="Only what the tiers cannot say; usually ''")


class _ExtractedConference(BaseModel):
    """Flat, all-string extraction target.

    Structured outputs cap schema complexity, so the model returns plain strings
    (empty when unknown) rather than the richer ``Conference`` schema with its
    optional date/enum fields. We parse and validate into ``Conference`` below.
    """

    acronym: str
    name: str
    subcategory: str = Field(
        description="Specific field(s) the conference belongs to; comma-separate "
        'multiple, e.g. "radiology, machine learning"'
    )
    category: str = Field(
        default="",
        description="Broad category or categories, comma-separated, normally from: "
        + ", ".join(CATEGORIES),
    )
    prior_abstract_deadline: str
    prior_late_abstract_deadline: str = Field(
        default="",
        description="Second, later abstract deadline of the prior edition "
        "(poster-only or late-breaking), or '' if it published only one",
    )
    prior_paper_deadline: str
    prior_decision_deadline: str = Field(
        default="",
        description="Acceptance decision (author notification) date of the prior edition, or ''",
    )
    prior_start_date: str
    prior_end_date: str
    upcoming_abstract_deadline: str
    upcoming_late_abstract_deadline: str = Field(
        default="",
        description="Second, later abstract deadline of the upcoming edition "
        "(poster-only or late-breaking), or '' if it publishes only one",
    )
    upcoming_paper_deadline: str
    upcoming_decision_deadline: str = Field(
        default="",
        description="Acceptance decision (author notification) date of the upcoming edition, or ''",
    )
    upcoming_start_date: str
    upcoming_end_date: str
    abstract_time: str = Field(
        default="",
        description="Time of day the abstract deadline closes, 24-hour HH:MM, or ''",
    )
    abstract_timezone: str = Field(
        default="",
        description="Zone of the abstract deadline time: 'AoE', 'UTC', a region code "
        "like 'ET' / 'CET', or an IANA name; or ''",
    )
    late_abstract_time: str = Field(
        default="",
        description="Time of day the late abstract deadline closes, 24-hour HH:MM, or ''",
    )
    late_abstract_timezone: str = Field(
        default="",
        description="Zone of the late abstract deadline time: 'AoE', 'UTC', a region code "
        "like 'ET' / 'CET', or an IANA name; or ''",
    )
    paper_time: str = Field(
        default="",
        description="Time of day the paper deadline closes, 24-hour HH:MM, or ''",
    )
    paper_timezone: str = Field(
        default="",
        description="Zone of the paper deadline time: 'AoE', 'UTC', a region code "
        "like 'ET' / 'CET', or an IANA name; or ''",
    )
    prior_location: str = Field(default="", description="Host city / venue of the prior edition, or ''")
    upcoming_location: str = Field(default="", description="Host city / venue of the upcoming edition, or ''")
    stable_location: str = Field(
        default="",
        description="'true' when the conference is held in the same place every year, else ''",
    )
    url: str
    remote_option: str
    archival: str = Field(
        default="",
        description="'yes' when accepted submissions are published in archival "
        "proceedings or a journal (supplement), 'no' when the meeting is "
        "non-archival, or '' if the notes do not say",
    )
    formats: str = Field(
        description="Submission/presentation formats offered, comma-separated, any of: "
        "abstract, paper, poster, oral (or '' if the notes do not say)"
    )
    prior_cost: _ExtractedCost = Field(
        default_factory=_ExtractedCost,
        description="Registration cost tiers of the prior edition (all '' if unknown)",
    )
    upcoming_cost: _ExtractedCost = Field(
        default_factory=_ExtractedCost,
        description="Registration cost tiers of the upcoming edition (all '' if unpublished)",
    )
    attendance: str = Field(
        description="Total attendee count as a plain integer (digits only), or '' if unknown"
    )

    @field_validator("prior_cost", "upcoming_cost", mode="before")
    @classmethod
    def _cost_from_text(cls, value):
        """Accept a cost given as text: tier lines are parsed, and any other
        text is taken as the regular rate ('' is no cost)."""
        if isinstance(value, str):
            text = value.strip()
            return parse_cost(text) or ({"regular": text} if text else {})
        return value
    attendance_year: str = Field(
        description="Four-digit year the attendance figure describes, or ''"
    )
    attendance_source: str = Field(
        description="Source URL the attendance figure was taken from, or ''"
    )
    notes: str


class _ExtractedList(BaseModel):
    """Wrapper so the model returns a list under a single JSON schema."""

    conferences: List[_ExtractedConference]


def _parse_date(value: str) -> Optional[date]:
    try:
        return date.fromisoformat(value.strip()) if value and value.strip() else None
    except ValueError:
        return None


def _clean(value: str) -> Optional[str]:
    value = value.strip() if value else ""
    return value or None


def _parse_int(value: str) -> Optional[int]:
    """Parse an integer from a possibly-formatted string (e.g. "45,000"); None if not."""
    if not value:
        return None
    digits = re.sub(r"[,\s]", "", value.strip())
    try:
        return int(digits) if digits else None
    except ValueError:
        return None


def _to_conference(item: _ExtractedConference) -> Optional[Conference]:
    """Convert a flat extracted record into a typed ``Conference`` (or None)."""
    if not (item.acronym.strip() and item.name.strip() and item.subcategory.strip()):
        return None

    try:
        remote = RemoteOption(item.remote_option.strip().lower()) if item.remote_option.strip() else None
    except ValueError:
        remote = None
    try:
        archival = normalize_archival(item.archival)
    except ValueError:
        archival = None

    return Conference(
        acronym=item.acronym.strip(),
        name=item.name.strip(),
        subcategories=normalize_subcategories(item.subcategory),
        categories=normalize_categories(item.category),
        prior_abstract_deadline=_parse_date(item.prior_abstract_deadline),
        prior_late_abstract_deadline=_parse_date(item.prior_late_abstract_deadline),
        prior_paper_deadline=_parse_date(item.prior_paper_deadline),
        prior_decision_deadline=_parse_date(item.prior_decision_deadline),
        prior_start_date=_parse_date(item.prior_start_date),
        prior_end_date=_parse_date(item.prior_end_date),
        upcoming_abstract_deadline=_parse_date(item.upcoming_abstract_deadline),
        upcoming_late_abstract_deadline=_parse_date(
            item.upcoming_late_abstract_deadline
        ),
        upcoming_paper_deadline=_parse_date(item.upcoming_paper_deadline),
        upcoming_decision_deadline=_parse_date(item.upcoming_decision_deadline),
        upcoming_start_date=_parse_date(item.upcoming_start_date),
        upcoming_end_date=_parse_date(item.upcoming_end_date),
        abstract_time=_clean(item.abstract_time),
        abstract_timezone=_clean(item.abstract_timezone),
        late_abstract_time=_clean(item.late_abstract_time),
        late_abstract_timezone=_clean(item.late_abstract_timezone),
        paper_time=_clean(item.paper_time),
        paper_timezone=_clean(item.paper_timezone),
        prior_location=_clean(item.prior_location),
        upcoming_location=_clean(item.upcoming_location),
        stable_location=item.stable_location.strip().lower() == "true",
        url=_clean(item.url),
        remote_option=remote,
        archival=archival,
        formats=normalize_formats(item.formats),
        prior_cost=normalize_cost(item.prior_cost.model_dump()),
        upcoming_cost=normalize_cost(item.upcoming_cost.model_dump()),
        attendance=_parse_int(item.attendance),
        attendance_year=_parse_int(item.attendance_year),
        attendance_source=_clean(item.attendance_source),
        notes=_clean(item.notes),
    )


def _known_checklist(subcategories: List[str], known: "Optional[Iterable[Conference]]") -> str:
    """Bullet list of the stored conferences in the requested subcategories."""
    subs = {s.strip().lower() for s in subcategories}
    lines = [
        f"- {conf.acronym} — {conf.name}"
        for conf in known or []
        if set(conf.subcategories) & subs
    ]
    return "\n".join(lines) if lines else "- (none recorded yet for this field)"


def _attendance_hints_block(hints: "Optional[dict]") -> str:
    """Render the 'last known attendance source' guidance for the research prompt.

    ``hints`` maps an acronym to ``{"source": url, "year": int|None}`` (see
    :func:`database.known_attendance_sources`). On a refresh this tells the model
    to re-check the URL a figure last came from -- and, when that URL is
    year-stamped, the next edition's URL -- before searching afresh. Returns an
    empty string when there are no hints, so a first-time run's prompt is unchanged.
    """
    if not hints:
        return ""
    lines = []
    for acronym in sorted(hints):
        entry = hints[acronym] or {}
        url = entry.get("source")
        if not url:
            continue
        year = entry.get("year")
        lines.append(f"- {acronym}{f' ({year})' if year else ''}: {url}")
    if not lines:
        return ""
    body = "\n".join(lines)
    return (
        "A previously found attendance source is listed for some conferences below. "
        "On this refresh, check that exact URL FIRST; if it still states a current "
        "attendance figure, use it. If the URL contains an edition year (e.g. "
        "\".../2025/...\" or \"...2025...\"), also try the same URL with the year "
        "advanced to the next edition(s), since organizers often reuse the URL "
        "pattern. Only search the web afresh if neither yields a current figure. "
        "When you do, report the URL you actually used.\n"
        "Last known attendance sources:\n"
        f"{body}"
    )


def _research_prompt(subcategories: List[str]) -> str:
    """The user-facing research instruction, shared by both backends."""
    return (
        "Find the major conferences in the following "
        f"{'fields' if len(subcategories) > 1 else 'field'}: "
        f"{', '.join(subcategories)}. Search the web for current dates and details, "
        "then summarize each conference and its key dates."
    )


def _research(
    client, subcategories: List[str], model: str, max_tokens: int,
    attendance_hints: "Optional[dict]" = None,
    known: "Optional[Iterable[Conference]]" = None,
) -> str:
    """Run the web-search agentic loop and return the model's research text."""
    system = _RESEARCH_SYSTEM.format(
        checklist=_known_checklist(subcategories, known),
        attendance_hints=_attendance_hints_block(attendance_hints),
    )
    return _research_loop(client, system, _research_prompt(subcategories), model, max_tokens)


def _research_loop(client, system: str, prompt: str, model: str, max_tokens: int) -> str:
    """The API web-search loop for a given system prompt and instruction."""
    messages = [{"role": "user", "content": prompt}]

    response = client.messages.create(
        model=model,
        max_tokens=max_tokens,
        system=system,
        thinking={"type": "adaptive"},
        tools=[_WEB_SEARCH_TOOL],
        messages=messages,
    )

    # The web-search tool runs a server-side loop; on pause_turn we re-send the
    # accumulated turn so the server resumes where it left off.
    continuations = 0
    while response.stop_reason == "pause_turn" and continuations < _MAX_CONTINUATIONS:
        messages = [
            {"role": "user", "content": prompt},
            {"role": "assistant", "content": response.content},
        ]
        response = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            thinking={"type": "adaptive"},
            tools=[_WEB_SEARCH_TOOL],
            messages=messages,
        )
        continuations += 1

    return "\n".join(block.text for block in response.content if block.type == "text")


def _extract(client, research_text: str, model: str, max_tokens: int) -> List[Conference]:
    """Turn research text into validated ``Conference`` records."""
    response = client.messages.parse(
        model=model,
        max_tokens=max_tokens,
        system=_EXTRACT_SYSTEM,
        messages=[{"role": "user", "content": research_text}],
        output_format=_ExtractedList,
    )
    parsed = response.parsed_output
    if not parsed:
        return []
    return [c for c in (_to_conference(item) for item in parsed.conferences) if c is not None]


# --- Claude Code CLI backend ----------------------------------------------


class BackendUnavailableError(RuntimeError):
    """A discovery backend's prerequisite (package, CLI, or key) is missing."""


def _anthropic_client():
    """Return an Anthropic client for the ``api`` backend, or raise a helpful error."""
    try:
        import anthropic  # imported lazily: only the `api` backend needs it
    except ImportError as exc:
        raise BackendUnavailableError(
            "The 'api' backend needs the anthropic package. Install it with "
            "pip install 'conference_agent[discover]'."
        ) from exc
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise BackendUnavailableError(
            "The 'api' backend needs ANTHROPIC_API_KEY set in the environment."
        )
    return anthropic.Anthropic()


def _claude_cli_path() -> str:
    """Locate the ``claude`` CLI or raise a helpful error."""
    path = shutil.which("claude")
    if not path:
        raise BackendUnavailableError(
            "The 'claude' CLI was not found on PATH. Install Claude Code "
            "(https://docs.claude.com/claude-code) to use the default "
            "'claude-code' backend, or use the 'api' backend (`--backend api`) "
            "to call the Anthropic API instead."
        )
    return path


def _run_claude_cli(
    prompt: str,
    *,
    append_system: Optional[str] = None,
    tools: Optional[List[str]] = None,
    json_schema: Optional[dict] = None,
    model: Optional[str] = None,
    timeout: int,
) -> dict:
    """Invoke ``claude -p`` headlessly and return the parsed JSON result payload.

    The subprocess is run with ``ANTHROPIC_API_KEY`` removed from its environment
    so the CLI authenticates via the user's Claude Code subscription rather than
    falling back to the metered API.
    """
    cmd = [_claude_cli_path(), "-p", prompt, "--output-format", "json"]
    if append_system:
        cmd += ["--append-system-prompt", append_system]
    if tools is not None:
        # An empty list disables all tools ("" per the CLI); a populated list
        # restricts the session to exactly those built-in tools and pre-approves
        # them so headless runs do not stall on a permission prompt.
        cmd += ["--tools", ",".join(tools)]
        if tools:
            cmd += ["--allowedTools", *tools]
    if json_schema is not None:
        cmd += ["--json-schema", json.dumps(json_schema)]
    if model:
        cmd += ["--model", model]

    env = {k: v for k, v in os.environ.items() if k != ANTHROPIC_API_KEY_ENV}
    try:
        proc = subprocess.run(  # cmd is a resolved CLI path + controlled flags, no shell  # nosec B603
            cmd, capture_output=True, text=True, timeout=timeout, env=env
        )
    except subprocess.TimeoutExpired as exc:  # pragma: no cover - timing dependent
        raise RuntimeError(f"claude CLI timed out after {timeout}s") from exc

    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or "no output"
        raise RuntimeError(f"claude CLI failed (exit {proc.returncode}): {detail}")
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"could not parse claude CLI output as JSON: {proc.stdout[:500]!r}"
        ) from exc
    if payload.get("is_error"):
        raise RuntimeError(f"claude CLI returned an error: {payload.get('result')}")
    return payload


def _research_via_cli(
    subcategories: List[str], model: Optional[str], attendance_hints: "Optional[dict]" = None,
    known: "Optional[Iterable[Conference]]" = None,
) -> str:
    """Run the research phase through the headless ``claude`` CLI."""
    system = _RESEARCH_SYSTEM.format(
        checklist=_known_checklist(subcategories, known),
        attendance_hints=_attendance_hints_block(attendance_hints),
    )
    return _research_text_via_cli(system, _research_prompt(subcategories), model)


def _research_text_via_cli(system: str, prompt: str, model: Optional[str]) -> str:
    """The CLI web-search research call for a given system prompt and instruction."""
    payload = _run_claude_cli(
        prompt,
        append_system=system,
        tools=["WebSearch", "WebFetch"],
        model=model,
        timeout=_CLI_RESEARCH_TIMEOUT,
    )
    return payload.get("result", "")


def _extract_via_cli(research_text: str, model: Optional[str]) -> List[Conference]:
    """Run the extraction phase through the headless ``claude`` CLI."""
    payload = _run_claude_cli(
        research_text,
        append_system=_EXTRACT_SYSTEM,
        tools=[],  # extraction needs no tools
        json_schema=_ExtractedList.model_json_schema(),
        model=model,
        timeout=_CLI_EXTRACT_TIMEOUT,
    )
    data = payload.get("structured_output")
    if not data:
        return []
    parsed = _ExtractedList.model_validate(data)
    return [c for c in (_to_conference(item) for item in parsed.conferences) if c is not None]


# --- Public entry point ----------------------------------------------------


def discover_conferences(
    subcategories: Optional[Iterable[str]] = None,
    backend: str = DEFAULT_BACKEND,
    model: Optional[str] = None,
    max_tokens: int = 16000,
    attendance_hints: "Optional[dict]" = None,
    known: "Optional[Iterable[Conference]]" = None,
) -> List[Conference]:
    """Discover conferences for the given subcategories and return typed records.

    Args:
        subcategories: Fields to search (e.g. ``["radiology"]``). Required;
            to survey every field, pass
            :func:`database.discovery_subcategories` (what the CLI does when
            no field is given).
        backend: ``"claude-code"`` (default) drives the local ``claude`` CLI on
            the user's Claude Code subscription; ``"api"`` calls the Anthropic
            API directly (requires ``ANTHROPIC_API_KEY`` and credits).
        model: Model id to drive the agent. ``None`` uses
            :data:`config.ANTHROPIC_MODEL` for the API backend and Claude Code's
            configured model for the CLI backend.
        max_tokens: Output token ceiling per API call (API backend only).
        attendance_hints: Optional ``{acronym: {"source": url, "year": int}}`` map
            of previously found attendance sources (see
            :func:`database.known_attendance_sources`). On a refresh, the research
            prompt re-checks these URLs (and their year-bumped successors) before
            searching afresh, so a known figure's source is reused.
        known: The conferences already stored (e.g. ``database.query_conferences()``).
            Those in the requested fields are listed in the prompt as a checklist
            the survey must cover, under their stored names.

    Returns:
        A list of ``Conference`` records.
    """
    if backend not in DISCOVERY_BACKENDS:
        raise ValueError(
            f"Unknown discovery backend {backend!r}; expected one of "
            f"{', '.join(DISCOVERY_BACKENDS)}."
        )

    subs = list(subcategories or [])
    if not subs:
        raise ValueError(
            "discover_conferences needs at least one subcategory; pass "
            "database.discovery_subcategories() to survey every field."
        )

    if backend == "claude-code":
        research_text = _research_via_cli(subs, model, attendance_hints, known)
        if not research_text.strip():
            return []
        return _extract_via_cli(research_text, model)

    # backend == "api"
    resolved_model = model or ANTHROPIC_MODEL
    client = _anthropic_client()
    research_text = _research(client, subs, resolved_model, max_tokens, attendance_hints, known)
    if not research_text.strip():
        return []
    return _extract(client, research_text, resolved_model, max_tokens)


# --- Targeted re-check of named series --------------------------------------

_REFRESH_PROMPT = """\
Re-check ONLY the conferences listed below; do not add any others. For each, \
verify against its official site -- including its "Important Dates", "Call for \
Abstracts", and "Submit" pages -- whether:
- a submission deadline has been extended, moved, or newly announced (extensions \
  are often posted shortly before a deadline or within days after it passes),
- the meeting dates or location have changed,
- the next edition has been announced, if the recorded upcoming edition has \
  already taken place (the edition that took place then becomes the prior one),
- the time of day and time zone at which each submission deadline closes \
  (abstract_time / abstract_timezone, and likewise for the late abstract and \
  paper) -- read them from the call for abstracts / important dates page, and \
  re-read them for a newly announced edition rather than assuming last year's.

Report the full current record for each conference -- every field your \
instructions list, not only what changed -- one conference at a time.

Currently recorded:
{targets}"""


def _describe_target(conf: Conference) -> str:
    """One line per target: identity, link, and the dates currently on record."""

    def edition(prefix: str) -> str:
        parts = []
        for label, suffix in (
            ("abstract", "abstract_deadline"),
            ("late abstract", "late_abstract_deadline"),
            ("paper", "paper_deadline"),
            ("decision", "decision_deadline"),
            ("start", "start_date"),
            ("end", "end_date"),
        ):
            value = getattr(conf, f"{prefix}_{suffix}")
            if value:
                parts.append(f"{label} {value.isoformat()}")
        location = getattr(conf, f"{prefix}_location")
        if location:
            parts.append(f"in {location}")
        return ", ".join(parts) or "none recorded"

    link = f" -- {conf.url}" if conf.url else ""
    time = (
        "; deadline time: " + conf.deadline_time.replace("\n", " / ")
        if conf.deadline_time
        else ""
    )
    return (
        f"- {conf.acronym} -- {conf.name} [{conf.subcategory}]"
        f"{' (' + conf.category + ')' if conf.category else ''}{link}\n"
        f"  upcoming: {edition('upcoming')}; prior: {edition('prior')}{time}"
    )


def refresh_conferences(
    targets: Iterable[Conference],
    backend: str = DEFAULT_BACKEND,
    model: Optional[str] = None,
    max_tokens: int = 16000,
    attendance_hints: "Optional[dict]" = None,
) -> List[Conference]:
    """Re-research specific, already-known series and return their current records.

    The targeted counterpart to :func:`discover_conferences`: rather than surveying
    a whole field, the research phase checks only ``targets`` -- given their
    official links and the dates on record -- for extended deadlines, changed
    dates, or a newly announced edition. Extraction is unchanged. Only records
    that match a target are returned, under the target's stored name (see
    :func:`_match_targets`).
    """
    if backend not in DISCOVERY_BACKENDS:
        raise ValueError(
            f"Unknown discovery backend {backend!r}; expected one of "
            f"{', '.join(DISCOVERY_BACKENDS)}."
        )
    targets = list(targets)
    if not targets:
        return []
    system = _RESEARCH_SYSTEM.format(
        checklist="\n".join(f"- {t.acronym} — {t.name}" for t in targets),
        attendance_hints=_attendance_hints_block(attendance_hints),
    )
    prompt = _REFRESH_PROMPT.format(targets="\n".join(_describe_target(t) for t in targets))

    if backend == "claude-code":
        research_text = _research_text_via_cli(system, prompt, model)
        if not research_text.strip():
            return []
        found = _extract_via_cli(research_text, model)
    else:
        resolved_model = model or ANTHROPIC_MODEL
        client = _anthropic_client()
        research_text = _research_loop(client, system, prompt, resolved_model, max_tokens)
        if not research_text.strip():
            return []
        found = _extract(client, research_text, resolved_model, max_tokens)
    return _match_targets(found, targets)


def _match_targets(found: Iterable[Conference], targets: List[Conference]) -> List[Conference]:
    """The researched records that belong to a target, renamed to its stored name.

    A record matches the target with the same name id, or else the one target
    with the same acronym (the model sometimes re-words a name despite the
    prompt). Records matching no target are dropped, so the result merges back
    without introducing unrelated rows (see
    :func:`database.apply_refreshed_conferences`).
    """
    by_id = {t.id: t for t in targets}
    by_acronym: dict = {}
    for t in targets:
        by_acronym.setdefault(t.acronym.strip().upper(), []).append(t)
    out: List[Conference] = []
    for conf in found:
        target = by_id.get(conf.id)
        if target is None:
            same = by_acronym.get(conf.acronym.strip().upper(), [])
            target = same[0] if len(same) == 1 else None
        if target is not None:
            out.append(conf.model_copy(update={"name": target.name}))
    return out


# --- Submission guidelines ---------------------------------------------------

# How the guideline text is written, shared by the research and extraction
# prompts so both describe the same format.
_GUIDELINES_FORMAT = """\
Write each as either a short paragraph or bullet lines that each start with \
"- ", one per line; prefer bullets for three or more distinct requirements. \
Keep each under about 1,000 characters, and end it with one line naming the \
call it comes from, e.g. "Per the 2027 call for abstracts." (the upcoming \
edition's call when it is published, otherwise the most recent edition's, and \
say so).

Leave out every deadline and date of the submission cycle: submission \
deadlines and times, when submission opens or closes, late-breaking windows, \
notification, camera-ready, registration, disclosure, video, or supplementary \
due dates, and when accepted abstracts are published. The table records the \
deadlines in their own columns, and these dates change every year. A rule that \
itself depends on a date (e.g. "work published before the meeting is \
ineligible") stays, phrased without the calendar date where possible. A \
requirement whose only content is its due date (e.g. "a video is required by \
Nov 16") keeps the requirement and drops the date ("a 20-30 minute video is \
required")."""

_GUIDELINES_SYSTEM = """\
You are a research assistant that records the submission requirements of \
academic and professional conferences. Use web search to read each \
conference's official call for abstracts, call for papers, abstract \
submission instructions, and author guidelines.

For each conference, report:
- the ABSTRACT guidelines: the word or character limit (and whether the title, \
  authors, or spaces count), the title length limit, the required structure or \
  headings (e.g. Background / Methods / Results / Conclusions), whether figures \
  or tables are allowed, limits on the number of submissions or authors, the \
  submission system or template, the presentation types offered (oral vs \
  poster), fees, and originality, embargo, or prior-publication rules -- \
  whatever the official source states. For a paper-only venue whose "abstract" \
  is only a registration step before the full paper, describe that step briefly.
- the PAPER guidelines: the requirements for a full paper / manuscript \
  submission -- page limit, whether references or appendices count, the \
  template (LaTeX / Word style), anonymization (double-blind), supplementary \
  material, dual-submission policy, and the proceedings or journal track. Most \
  clinical / medical-society meetings take abstracts only: report no paper \
  guidelines for a conference without a full-paper track.

""" + _GUIDELINES_FORMAT + """

State only what an official source says; do not guess or add generic advice. \
Say so when a conference publishes no guidelines. Report every conference under \
its full name exactly as listed, one conference at a time."""

_GUIDELINES_PROMPT = """\
Find the abstract and full-paper submission guidelines of ONLY these \
conferences (today is {today}):
{targets}"""

_GUIDELINES_EXTRACT_SYSTEM = """\
Convert the research notes into one record per conference: its full name \
exactly as the notes give it, its abstract_guidelines, and its \
paper_guidelines. Use "" for a field the notes give no guidelines for (and for \
paper_guidelines when the conference has no full-paper track). Keep the \
requirements the notes state and nothing else; do not invent values. """ + _GUIDELINES_FORMAT


class _ExtractedGuidelines(BaseModel):
    name: str
    acronym: str = ""
    abstract_guidelines: str = Field(
        default="", description="Abstract submission requirements, or ''"
    )
    paper_guidelines: str = Field(
        default="", description="Full-paper submission requirements, or ''"
    )


class _ExtractedGuidelinesList(BaseModel):
    conferences: List[_ExtractedGuidelines]


def _describe_guidelines_target(conf: Conference) -> str:
    """One line per target: identity, link, and the upcoming deadlines."""
    deadlines = [
        f"{label} {value.isoformat()}"
        for label, value in (
            ("abstract", conf.upcoming_abstract_deadline),
            ("late abstract", conf.upcoming_late_abstract_deadline),
            ("paper", conf.upcoming_paper_deadline),
        )
        if value
    ]
    link = f" -- {conf.url}" if conf.url else ""
    formats = f"; formats: {conf.format}" if conf.format else ""
    return (
        f"- {conf.acronym} -- {conf.name}{link}\n"
        f"  upcoming deadlines: {', '.join(deadlines) or 'none recorded'}{formats}"
    )


def _research_and_extract(
    system: str,
    prompt: str,
    extract_system: str,
    schema: type,
    backend: str,
    model: Optional[str],
    max_tokens: int,
):
    """Run a two-phase pass (web-search research, then a structured extraction
    into ``schema``) and return the parsed result, or ``None`` when the research
    found nothing."""
    if backend not in DISCOVERY_BACKENDS:
        raise ValueError(
            f"Unknown discovery backend {backend!r}; expected one of "
            f"{', '.join(DISCOVERY_BACKENDS)}."
        )
    if backend == "claude-code":
        research_text = _research_text_via_cli(system, prompt, model)
        if not research_text.strip():
            return None
        payload = _run_claude_cli(
            research_text,
            append_system=extract_system,
            tools=[],
            json_schema=schema.model_json_schema(),
            model=model,
            timeout=_CLI_EXTRACT_TIMEOUT,
        )
        data = payload.get("structured_output")
        return schema.model_validate(data) if data else None
    resolved_model = model or ANTHROPIC_MODEL
    client = _anthropic_client()
    research_text = _research_loop(client, system, prompt, resolved_model, max_tokens)
    if not research_text.strip():
        return None
    response = client.messages.parse(
        model=resolved_model,
        max_tokens=max_tokens,
        system=extract_system,
        messages=[{"role": "user", "content": research_text}],
        output_format=schema,
    )
    return response.parsed_output


def _pair_targets(items: Iterable, targets: List[Conference]) -> list:
    """Pair each extracted ``item`` (with ``name`` / ``acronym``) with the target
    it describes, by name id, else by a unique acronym; unmatched items are
    dropped. Returns ``[(target, item), ...]``."""
    by_id = {t.id: t for t in targets}
    by_acronym: dict = {}
    for t in targets:
        by_acronym.setdefault(t.acronym.strip().upper(), []).append(t)
    out = []
    for item in items:
        target = by_id.get(name_id(item.name)) if item.name.strip() else None
        if target is None:
            same = by_acronym.get(item.acronym.strip().upper(), [])
            target = same[0] if len(same) == 1 else None
        if target is not None:
            out.append((target, item))
    return out


def research_guidelines(
    targets: Iterable[Conference],
    backend: str = DEFAULT_BACKEND,
    model: Optional[str] = None,
    max_tokens: int = 16000,
    today: Optional[date] = None,
) -> dict:
    """Research the abstract and paper submission guidelines of ``targets``.

    Two phases like :func:`discover_conferences` (web-search research, then a
    structured extraction), but with prompts about the call for abstracts /
    papers only. Returns ``{target id: {"abstract_guidelines": str | None,
    "paper_guidelines": str | None}}`` for the targets the research matched
    (by name id, else by a unique acronym).
    """
    targets = list(targets)
    if not targets:
        return {}
    prompt = _GUIDELINES_PROMPT.format(
        today=(today or date.today()).isoformat(),
        targets="\n".join(_describe_guidelines_target(t) for t in targets),
    )
    parsed = _research_and_extract(
        _GUIDELINES_SYSTEM, prompt, _GUIDELINES_EXTRACT_SYSTEM,
        _ExtractedGuidelinesList, backend, model, max_tokens,
    )
    if not parsed:
        return {}
    return {
        target.id: {
            "abstract_guidelines": normalize_guidelines(item.abstract_guidelines),
            "paper_guidelines": normalize_guidelines(item.paper_guidelines),
        }
        for target, item in _pair_targets(parsed.conferences, targets)
    }


# --- Cost reformat ------------------------------------------------------------

_COST_REFORMAT_SYSTEM = """\
Each input line is an id, a tab, and one conference edition's registration \
cost written as free text. Rewrite each into cost tiers, one record per id, \
copying the id exactly. Use only the amounts the text states; do not invent, \
convert, or look up values, and keep each amount's currency. When the text \
names a currency for all its amounts (e.g. "(CAD)"), write that currency's \
symbol (CA$) on each amount. A text that gives no fees (e.g. "Fees not \
published") has every tier "".

""" + _COST_FORMAT


class _ReformattedCost(_ExtractedCost):
    id: str


class _ReformattedCostList(BaseModel):
    costs: List[_ReformattedCost]


def reformat_costs(
    texts: dict,
    backend: str = DEFAULT_BACKEND,
    model: Optional[str] = None,
    max_tokens: int = 16000,
) -> dict:
    """Rewrite free-text costs into the tier format, without web search.

    ``texts`` maps any key to stored cost text;
    returns ``{key: tier text | None}`` (see :func:`models.normalize_cost`) for
    the keys the model returned. One extraction call for all of ``texts``.
    """
    if not texts:
        return {}
    # Numbered lines: a model copies a short number back more reliably than a
    # long key.
    keys = list(texts)
    prompt = "\n".join(f"{i}\t{' '.join(str(texts[k]).split())}" for i, k in enumerate(keys, 1))
    if backend == "claude-code":
        payload = _run_claude_cli(
            prompt,
            append_system=_COST_REFORMAT_SYSTEM,
            tools=[],
            json_schema=_ReformattedCostList.model_json_schema(),
            model=model,
            timeout=_CLI_EXTRACT_TIMEOUT * 2,
        )
        data = payload.get("structured_output")
        if not data:  # the CLI sometimes returns the JSON only as the result text
            try:
                data = json.loads(payload.get("result") or "")
            except json.JSONDecodeError:
                data = None
        parsed = _ReformattedCostList.model_validate(data) if data else None
    elif backend == "api":
        response = _anthropic_client().messages.parse(
            model=model or ANTHROPIC_MODEL,
            max_tokens=max_tokens,
            system=_COST_REFORMAT_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
            output_format=_ReformattedCostList,
        )
        parsed = response.parsed_output
    else:
        raise ValueError(f"Unknown discovery backend {backend!r}")
    if not parsed:
        return {}
    out = {}
    for item in parsed.costs:
        index = item.id.strip()
        if index.isdigit() and 1 <= int(index) <= len(keys):
            out[keys[int(index) - 1]] = normalize_cost(item.model_dump(exclude={"id"}))
    return out


# --- Registration -------------------------------------------------------------

# What each registration item means, shared by the research and extraction
# prompts so both describe the same fields.
_REGISTRATION_FORMAT = """\
For the UPCOMING edition only (the one whose dates are listed), report:
- opens: the date registration opens (or opened).
- early_bird_deadline: the last day of the early-bird (lowest, earliest) rate. \
When there are several rate tiers (e.g. early / advance / regular), this is the \
end of the first one. When the only published price change is a late fee from \
some date on, the day before that date is the early-bird deadline.
- final_deadline: the last day to register, as published (e.g. the close of \
online or advance registration). Leave it blank when no closing date is \
published (e.g. registration simply stays open on site).
- refund_deadline: the last day a cancellation is refunded (fully or in part).
- notes: almost always "". Use it only for a fact that changes whether or \
where someone can register and that the four dates cannot express: \
registration is by lottery or invitation, is capped or sold out / waitlisted, \
or happens on a separate site or with a separate deadline for one location of \
a multi-site meeting. One short sentence. Do NOT use notes for intermediate or \
later rate tiers (advance, standard, late, on-site rates), group, member, or \
student registration, membership deadlines, hotel or housing dates, partial or \
emergency refund rules, prices (recorded elsewhere), times of day, links, or a \
restatement of the dates.

Write every date as YYYY-MM-DD, or YYYY-MM when only the month is published \
("registration opens in January 2027" -> 2027-01). Use "" for anything the \
official sources do not publish -- do not guess, and do not carry over the \
previous edition's dates."""

_REGISTRATION_SYSTEM = """\
You are a research assistant that records the registration dates of academic \
and professional conferences. Use web search to read each conference's \
official registration page (and its fees, important-dates, cancellation / \
refund policy, and FAQ pages). Search thoroughly: try the conference site's \
registration and important-dates pages, the society's pages, and searches \
such as "<acronym> <year> registration", "<acronym> <year> early registration \
deadline", and "<acronym> <year> cancellation policy". If the upcoming \
edition's registration is not published yet, say so, and report a published \
opening date or month if one is announced.

""" + _REGISTRATION_FORMAT + """

State only what an official source says. Report every conference under its \
full name exactly as listed, one conference at a time."""

_REGISTRATION_PROMPT = """\
Find the registration dates of the upcoming edition of ONLY these \
conferences (today is {today}):
{targets}"""

_REGISTRATION_EXTRACT_SYSTEM = """\
Convert the research notes into one record per conference: its full name \
exactly as the notes give it, and the registration items of its upcoming \
edition. Keep what the notes state and nothing else; do not invent values. \
""" + _REGISTRATION_FORMAT


class _ExtractedRegistration(BaseModel):
    name: str
    acronym: str = ""
    opens: str = Field(default="", description="Registration opening date (YYYY-MM-DD or YYYY-MM), or ''")
    early_bird_deadline: str = Field(default="", description="Last day of the early-bird rate, or ''")
    final_deadline: str = Field(default="", description="Last day to register, or ''")
    refund_deadline: str = Field(default="", description="Last day for a refunded cancellation, or ''")
    notes: str = Field(
        default="",
        description="Only what the four dates cannot express; usually ''",
    )


class _ExtractedRegistrationList(BaseModel):
    conferences: List[_ExtractedRegistration]


def _describe_registration_target(conf: Conference) -> str:
    """One line per target: identity, link, and the upcoming meeting's dates."""
    if conf.upcoming_start_date:
        end = conf.upcoming_end_date or conf.upcoming_start_date
        when = f"meets {conf.upcoming_start_date.isoformat()} to {end.isoformat()}"
    else:
        when = "upcoming meeting dates not recorded"
    where = f" in {conf.upcoming_location}" if conf.upcoming_location else ""
    link = f" -- {conf.url}" if conf.url else ""
    return f"- {conf.acronym} -- {conf.name}{link}\n  {when}{where}"


def research_registration(
    targets: Iterable[Conference],
    backend: str = DEFAULT_BACKEND,
    model: Optional[str] = None,
    max_tokens: int = 16000,
    today: Optional[date] = None,
) -> dict:
    """Research the upcoming edition's registration dates of ``targets``.

    Two phases like :func:`research_guidelines`. Returns ``{target id:
    registration text | None}`` (the line format of
    :func:`models.normalize_registration`) for the targets the research matched.
    """
    targets = list(targets)
    if not targets:
        return {}
    prompt = _REGISTRATION_PROMPT.format(
        today=(today or date.today()).isoformat(),
        targets="\n".join(_describe_registration_target(t) for t in targets),
    )
    parsed = _research_and_extract(
        _REGISTRATION_SYSTEM, prompt, _REGISTRATION_EXTRACT_SYSTEM,
        _ExtractedRegistrationList, backend, model, max_tokens,
    )
    if not parsed:
        return {}
    return {
        target.id: normalize_registration(
            item.model_dump(include={key for key, _ in REGISTRATION_FIELDS})
        )
        for target, item in _pair_targets(parsed.conferences, targets)
    }


# --- Past editions ------------------------------------------------------------

_HISTORY_FORMAT = """\
For each EARLIER edition held since {since} (not the recorded editions listed \
with the conference, and not an edition that has not happened yet), report:
- start_date / end_date: the meeting's first and last day.
- location: the city and country (for the United States or Canada, the city \
and state or province), with the venue first when published, as "Venue, City, \
Country".
- abstract_deadline: that edition's main (earliest) abstract deadline.
- late_abstract_deadline: a later poster-only or late-breaking abstract \
deadline of the same edition, if one was published.
- paper_deadline: its full-paper submission deadline.
- decision_date: its main-round acceptance notification date.

Write every date as YYYY-MM-DD. Use "" for anything the sources do not state \
-- do not guess, and do not copy one edition's dates to another. A series \
held every other year has fewer editions; a year with no meeting is left out."""

_HISTORY_SYSTEM = """\
You are a research assistant that records the past editions of academic and \
professional conferences. Use web search to find each earlier edition's \
dates, location, and submission deadlines: the series' archive or past-meetings \
page, each year's own site or call for papers (often <acronym><year>.org or a \
year path on the society site), proceedings front matter, and archived \
announcements. Search thoroughly, one year at a time if needed (e.g. \
"<acronym> 2023 call for papers", "<acronym> 2022 important dates").

""" + _HISTORY_FORMAT + """

State only what a source says. Report every conference under its full name \
exactly as listed, one conference at a time."""

_HISTORY_PROMPT = """\
Find the earlier editions of ONLY these conferences (today is {today}):
{targets}"""

_HISTORY_EXTRACT_SYSTEM = """\
Convert the research notes into one record per conference: its full name \
exactly as the notes give it, and each earlier edition the notes describe. \
Keep what the notes state and nothing else; do not invent values. \
""" + _HISTORY_FORMAT


class _ExtractedPastEdition(BaseModel):
    start_date: str = Field(description="First day of the meeting (YYYY-MM-DD)")
    end_date: str = Field(default="", description="Last day of the meeting, or ''")
    location: str = Field(default="", description="Venue, City, Country; or ''")
    abstract_deadline: str = Field(default="", description="Main abstract deadline, or ''")
    late_abstract_deadline: str = Field(default="", description="Late / poster abstract deadline, or ''")
    paper_deadline: str = Field(default="", description="Full-paper deadline, or ''")
    decision_date: str = Field(default="", description="Acceptance notification date, or ''")


class _ExtractedHistory(BaseModel):
    name: str
    acronym: str = ""
    editions: List[_ExtractedPastEdition] = Field(default_factory=list)


class _ExtractedHistoryList(BaseModel):
    conferences: List[_ExtractedHistory]


def _describe_history_target(conf: Conference) -> str:
    """One entry per target: identity, link, and the editions already recorded."""
    link = f" -- {conf.url}" if conf.url else ""
    recorded = []
    for edition in ("prior", "upcoming"):
        start = getattr(conf, f"{edition}_start_date")
        if start:
            where = getattr(conf, f"{edition}_location")
            recorded.append(f"{start.isoformat()}" + (f" in {where}" if where else ""))
    known = "; ".join(recorded) or "none"
    return f"- {conf.acronym} -- {conf.name}{link}\n  recorded editions (skip): {known}"


def _iso_or_none(value: str) -> Optional[str]:
    text = (value or "").strip()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


def research_history(
    targets: Iterable[Conference],
    backend: str = DEFAULT_BACKEND,
    model: Optional[str] = None,
    max_tokens: int = 16000,
    today: Optional[date] = None,
    years: Optional[int] = None,
) -> dict:
    """Research the earlier editions of ``targets``.

    Two phases like :func:`research_registration`. Returns ``{target id: [edition
    dict]}`` for the targets the research matched, each dict holding ``start``,
    ``end``, ``location``, and the ``abstract`` / ``late_abstract`` / ``paper`` /
    ``decision`` deadlines (ISO dates or None), the shape
    :func:`database.record_history` stores.
    """
    from conference_agent.config import HISTORY_YEARS

    targets = list(targets)
    if not targets:
        return {}
    today = today or date.today()
    since = str(today.year - (years or HISTORY_YEARS))
    prompt = _HISTORY_PROMPT.format(
        today=today.isoformat(),
        targets="\n".join(_describe_history_target(t) for t in targets),
    )
    parsed = _research_and_extract(
        _HISTORY_SYSTEM.format(since=since), prompt,
        _HISTORY_EXTRACT_SYSTEM.format(since=since),
        _ExtractedHistoryList, backend, model, max_tokens,
    )
    if not parsed:
        return {}
    out: dict = {}
    for target, item in _pair_targets(parsed.conferences, targets):
        editions = []
        for e in item.editions:
            start = _iso_or_none(e.start_date)
            if start is None:
                continue
            editions.append({
                "start": start,
                "end": _iso_or_none(e.end_date),
                "location": e.location.strip() or None,
                "abstract": _iso_or_none(e.abstract_deadline),
                "late_abstract": _iso_or_none(e.late_abstract_deadline),
                "paper": _iso_or_none(e.paper_deadline),
                "decision": _iso_or_none(e.decision_date),
            })
        out[target.id] = editions
    return out
