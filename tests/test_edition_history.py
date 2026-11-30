"""Past editions: the Past conference dates and Past locations columns.

``edition_history`` keeps editions no longer in the prior / upcoming slots,
one ``START | END | LOCATION`` line each. The Past columns list that history
plus the prior edition plus an upcoming one that has ended; Past locations
combines consecutive editions held in the same place.
"""

import json
import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest
from sqlalchemy.orm import Session

from conference_agent.cli import main
from conference_agent.database import (
    ConferenceRow,
    format_edition_history,
    get_engine,
    history_targets,
    merge_records,
    parse_edition_history,
    parse_past_editions,
    past_editions,
    past_locations,
    record_history,
    roll_past_editions,
)

_STATIC = Path(__file__).parent.parent / "conference_agent" / "web" / "static"
_TODAY = date(2026, 11, 12)
_ID = "edition-test-conference"


def _url(tmp_path):
    return f"sqlite:///{tmp_path / 'test.db'}"


def _row(url):
    with Session(get_engine(url)) as session:
        row = session.get(ConferenceRow, _ID)
        session.expunge(row)
        return row


def _base(**fields):
    record = {"name": "Edition Test Conference", "acronym": "ETC", "subcategory": "genomics"}
    record.update(fields)
    return record


def test_parse_and_format_history():
    text = "2023-06-01 | 2023-06-04 | Chicago, IL\n2024-06-02 | | \nnot a date\n2023-06-02 | 2023-06-05 | Elsewhere"
    assert parse_edition_history(text) == [
        (date(2024, 6, 2), None, None),
        # The near-duplicate start is the same edition: the first entry wins.
        (date(2023, 6, 1), date(2023, 6, 4), "Chicago, IL"),
    ]
    assert format_edition_history(parse_edition_history(text)) == (
        "2024-06-02\n2023-06-01 | 2023-06-04 | Chicago, IL"
    )
    assert format_edition_history([]) is None


def test_parse_past_editions_shapes_and_errors():
    expected = [(date(2023, 6, 1), date(2023, 6, 4), "Chicago, IL")]
    assert parse_past_editions([{"start": "2023-06-01", "end": "2023-06-04", "location": "Chicago, IL"}]) == expected
    assert parse_past_editions("2023-06-01 | 2023-06-04 | Chicago, IL") == expected
    assert parse_past_editions(["2023-06-01 2023-06-04 Chicago, IL"]) == expected
    assert parse_past_editions(["2023-06-01 - Chicago, IL"]) == [(date(2023, 6, 1), None, "Chicago, IL")]
    with pytest.raises(ValueError):
        parse_past_editions([{"location": "Chicago"}])
    with pytest.raises(ValueError):
        parse_past_editions("2023-06-04 | 2023-06-01 | Chicago")


def test_past_editions_and_grouped_locations():
    row = {
        "upcoming_start_date": "2026-11-01", "upcoming_end_date": "2026-11-05",
        "upcoming_location": "Boston, MA",
        "prior_start_date": "2025-11-02", "prior_end_date": "2025-11-06",
        "prior_location": "Boston,  MA",
        "edition_history": (
            "2024-11-03 | 2024-11-07 | Chicago, IL\n"
            "2023-11-04 | | chicago, il\n"
            "2022-11-05 | | \n"
            "2021-11-06 | | Chicago, IL"
        ),
    }
    eds = past_editions(row, _TODAY)
    assert [e[0].year for e in eds] == [2026, 2025, 2024, 2023, 2022, 2021]
    assert past_locations(row, _TODAY) == [
        (2025, 2026, "Boston, MA"),
        (2023, 2024, "Chicago, IL"),
        # 2022 has no location, so 2021 is not merged across it.
        (2021, 2021, "Chicago, IL"),
    ]
    # Before the upcoming meeting ends it is not past.
    assert past_editions(row, date(2026, 11, 3))[0][0] == date(2025, 11, 2)


def test_roll_archives_the_replaced_prior_edition(tmp_path):
    url = _url(tmp_path)
    merge_records([_base(
        prior_start_date="2024-06-01", prior_end_date="2024-06-04", prior_location="Chicago, IL",
        upcoming_start_date="2025-06-01", upcoming_end_date="2025-06-04", upcoming_location="Denver, CO",
    )], db_url=url)
    roll_past_editions(db_url=url, today=_TODAY)
    row = _row(url)
    assert row.prior_start_date == date(2025, 6, 1)
    assert row.edition_history == "2024-06-01 | 2024-06-04 | Chicago, IL"
    assert past_locations(row, _TODAY) == [(2025, 2025, "Denver, CO"), (2024, 2024, "Chicago, IL")]


def test_add_past_editions_and_reimport(tmp_path):
    url = _url(tmp_path)
    assert main([
        "--db", url, "add", "--conference-name", "Edition Test Conference",
        "--prior-conference-dates", "2025-06-01", "2025-06-04",
        "--past-editions", "2024-06-02", "2024-06-05", "Chicago,", "IL",
        "--past-editions", "2025-06-01", "-", "Ignored (held by the prior slot)",
    ]) == 0
    assert _row(url).edition_history == "2024-06-02 | 2024-06-05 | Chicago, IL"
    # The exported column re-imports (json) without duplicating.
    path = tmp_path / "rec.json"
    path.write_text(json.dumps([{
        "conference_name": "Edition Test Conference",
        "edition_history": "2024-06-02 | 2024-06-05 | Chicago, IL\n2023-06-03 | | Austin, TX",
    }]))
    assert main(["--db", url, "add", "--update", "--json", str(path)]) == 0
    assert _row(url).edition_history == (
        "2024-06-02 | 2024-06-05 | Chicago, IL\n2023-06-03 | | Austin, TX"
    )
    # An edition that has not ended is refused.
    assert main([
        "--db", url, "add", "--update", "--conference-name", "Edition Test Conference",
        "--past-editions", "2999-01-01",
    ]) == 1


def test_record_history_skips_slots_and_future(tmp_path):
    url = _url(tmp_path)
    merge_records([_base(
        prior_start_date="2025-06-01", prior_abstract_deadline="2025-02-01",
        upcoming_start_date="2027-06-01",
    )], db_url=url)
    assert [c.id for c in history_targets(db_url=url, today=_TODAY)] == [_ID]
    found = {_ID: [
        {"start": "2024-06-02", "end": "2024-06-05", "location": "Chicago, IL",
         "abstract": "2024-02-03", "paper": "2024-03-01", "decision": "2024-04-01"},
        # The prior edition (a slot) and a future one are not stored.
        {"start": "2025-06-02", "abstract": "2025-02-02"},
        {"start": "2027-06-01", "abstract": "2027-01-01"},
        # A deadline after its meeting is not stored.
        {"start": "2023-06-03", "location": "Austin, TX", "abstract": "2023-07-01"},
    ]}
    assert record_history(found, [_ID], db_url=url, today=_TODAY) == 1
    row = _row(url)
    assert row.edition_history == (
        "2024-06-02 | 2024-06-05 | Chicago, IL\n2023-06-03 | | Austin, TX"
    )
    assert row.abstract_deadline_history == "2024-02-03"
    assert row.paper_deadline_history == "2024-03-01"
    assert row.decision_deadline_history == "2024-04-01"
    assert row.history_checked == _TODAY
    assert history_targets(db_url=url, today=_TODAY) == []


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_browser_past_editions_match_python():
    row = {
        "upcoming_start_date": "2026-11-01", "upcoming_end_date": "2026-11-05",
        "upcoming_location": "Boston, MA",
        "prior_start_date": "2025-11-02", "prior_location": "Boston,  MA",
        "edition_history": (
            "2025-11-03 | 2025-11-06 | Duplicate\n"
            "2024-11-03 | 2024-11-07 | Chicago, IL\n2023-11-04 | | chicago, il\n"
            "2022-11-05\n2021-11-06 | | Chicago, IL"
        ),
    }
    now = "Date.UTC(2026, 10, 12, 12)"
    script = (
        f"const S = require({json.dumps(str(_STATIC / 'search.js'))});"
        f"const r = {json.dumps(row)};"
        f"process.stdout.write(JSON.stringify([S.pastEditions(r, {now}), S.pastLocations(r, {now})]));"
    )
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, check=True)
    eds, locs = json.loads(out.stdout)
    py_eds = past_editions(row, _TODAY)
    assert [(e["start"], e["end"], e["location"]) for e in eds] == [
        (s.isoformat(), e.isoformat() if e else None, loc) for s, e, loc in py_eds
    ]
    assert [(g["first"], g["last"], g["location"]) for g in locs] == [
        tuple(g) for g in past_locations(row, _TODAY)
    ]
