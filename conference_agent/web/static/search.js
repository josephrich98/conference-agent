/*
 * Boolean search query language for the conference table — browser port.
 *
 * This is a faithful port of `conference_agent/web/search.py`. The Python version compiles a
 * query string to a SQLAlchemy filter; this version compiles the same grammar to
 * a predicate `(row) => boolean` evaluated over the in-memory catalog (the static
 * `data/conferences.json` snapshot). The two must agree on which rows match —
 * `tests/test_search_parity.py` enforces that against the live database.
 *
 * Keep this in lockstep with `conference_agent/web/search.py`: the field registry, aliases,
 * tokenizer regex, parser, and comparison semantics are all mirrored from it.
 *
 * Exposes `buildPredicate(query)` (returns a `(row) => boolean`, or `null` for an
 * empty query meaning "match everything") and `sortRows(rows, sort, order)`, plus
 * the browser-only `keywordSearch(query, rows)` fallback (see the end of the file).
 */

// --- Field registry (mirrors conference_agent/web/search.py) --------------------------------

// Public text field -> underlying column(s). A scoped match is a case-insensitive
// substring OR-ed across the listed columns.
const TEXT_FIELDS = {
  conference: ["acronym", "name"],
  category: ["category"],
  subcategory: ["subcategory"],
  format: ["format"],
  location: ["upcoming_location", "prior_location"],
  past_location: ["prior_location", "edition_history"],
  airports: ["airports"],
  size: ["size"],
  remote: ["remote_option"],
  cost: ["upcoming_cost", "prior_cost"],
  registration: ["upcoming_registration", "prior_registration"],
  deadline_time: ["deadline_time"],
  abstract_guidelines: ["abstract_guidelines"],
  paper_guidelines: ["paper_guidelines"],
};

// Public date field -> how its value is found. Comparisons run against the
// value the column shows: ["upcoming", kind] the upcoming deadline while it is
// still ahead; ["past", kind] the most recent past deadline of that kind;
// [upcoming column, prior column] upcoming, falling back to prior.
const DATE_FIELDS = {
  abstract_due: ["upcoming", "abstract"],
  past_abstract_due: ["past", "abstract"],
  late_abstract_due: ["upcoming", "late_abstract"],
  past_late_abstract_due: ["past", "late_abstract"],
  paper_due: ["upcoming", "paper"],
  past_paper_due: ["past", "paper"],
  decision_due: ["upcoming", "decision"],
  past_decision_due: ["past", "decision"],
  conference_dates: ["upcoming_start_date", "prior_start_date"],
};

// Public integer (month) field -> underlying column.
const INT_FIELDS = {
  conference_month: "conference_month",
  abstract_month: "abstract_month",
  late_abstract_month: "late_abstract_month",
  paper_month: "paper_month",
};

// Public numeric field -> underlying column (values are counts: 5000, 5,000, 5k).
const NUMBER_FIELDS = {
  attendance: "attendance",
};

// Public percentage field -> underlying column (values: 20 or 20%).
const PERCENT_FIELDS = {
  acceptance: "acceptance_rate",
};

// Size buckets ranked by magnitude, for comparisons such as `size>=large`.
const SIZE_QUERY_RANK = { small: 1, medium: 2, large: 3, massive: 4 };

// Public venue-ranking field -> [column, {rank: order}]. A rank matches exactly
// (`core:A` is not `core:A*`), case-insensitively; a comparison runs on the
// order, better ranks being greater (`core>=A` is A* or A).
const RANK_FIELDS = {
  ccf: ["ccf_rank", { A: 3, B: 2, C: 1 }],
  core: ["core_rank", { "A*": 4, A: 3, B: 2, C: 1 }],
};

// Public yes/no field -> boolean column. `archival:yes` / `archival:no` match
// the stored answer exactly (`true` / `false` too); an unknown (null) value
// matches neither, and `archival:*` is any known answer. Mirrors `_BOOL_FIELDS`.
const BOOL_FIELDS = {
  archival: "archival",
};
const BOOL_VALUES = { yes: true, true: true, no: false, false: false };

// Columns scanned by a bare (unscoped) keyword.
const BARE_SEARCH_COLUMNS = [
  "acronym",
  "name",
  "category",
  "subcategory",
  "format",
  "upcoming_location",
  "prior_location",
  "size",
  "remote_option",
  "upcoming_cost",
  "prior_cost",
  "upcoming_registration",
  "prior_registration",
  "deadline_time",
  "abstract_guidelines",
  "paper_guidelines",
  "url",
  "notes",
];

// Legacy / convenience names accepted but not advertised.
const ALIASES = {
  name: "conference",
  acronym: "conference",
  formats: "format",
  remote_option: "remote",
  ccf_rank: "ccf",
  core_rank: "core",
  abstract: "abstract_due",
  deadline: "abstract_due",
  upcoming_abstract_deadline: "abstract_due",
  prior_abstract: "past_abstract_due",
  past_abstract: "past_abstract_due",
  late_abstract: "late_abstract_due",
  late_breaking: "late_abstract_due",
  poster_due: "late_abstract_due",
  upcoming_late_abstract_deadline: "late_abstract_due",
  prior_late_abstract: "past_late_abstract_due",
  past_late_abstract: "past_late_abstract_due",
  paper: "paper_due",
  upcoming_paper_deadline: "paper_due",
  prior_paper: "past_paper_due",
  past_paper: "past_paper_due",
  decision: "decision_due",
  notification: "decision_due",
  upcoming_decision_deadline: "decision_due",
  prior_decision: "past_decision_due",
  past_decision: "past_decision_due",
  acceptance_rate: "acceptance",
  upcoming: "conference_dates",
  date: "conference_dates",
  upcoming_start_date: "conference_dates",
  prior_start: "conference_dates",
  submission_month: "abstract_month",
};

class QueryError extends Error {}

function resolveField(name) {
  let key = name.toLowerCase();
  key = ALIASES[key] || key;
  if (
    !(key in TEXT_FIELDS) && !(key in DATE_FIELDS) && !(key in INT_FIELDS) &&
    !(key in NUMBER_FIELDS) && !(key in PERCENT_FIELDS) && !(key in RANK_FIELDS) &&
    !(key in BOOL_FIELDS)
  ) {
    throw new QueryError(`Unknown field: ${JSON.stringify(name)}`);
  }
  return key;
}

// --- Tokenizer (mirrors conference_agent/web/search.py) -------------------------------------

const OP_ALT = ">=|<=|=>|=<|>|<|=";
const OP_NORMALIZE = { "=>": ">=", "=<": "<=" };
const OPERATORS = new Set(["AND", "OR", "NOT"]);

// Sticky, single-line equivalent of the verbose Python regex. Alternatives, in
// order: whitespace, '(', ')', scoped field:value, quoted keyword, bare word.
const TOKEN_RE = new RegExp(
  [
    "\\s+",
    "(?<lparen>\\()",
    "(?<rparen>\\))",
    "(?<field>[A-Za-z_]\\w*)" +
      "(?:" +
      `\\s*:\\s*(?<colon_op>${OP_ALT})?` +
      "|" +
      `\\s*(?<bare_op>${OP_ALT})` +
      ")\\s*" +
      '(?<val>"[^"]*"|\\*|[^\\s()]+)',
    '(?<quoted>"[^"]*")',
    '(?<word>[^\\s()":]+)',
  ].join("|"),
  "y"
);

function tokenize(query) {
  const tokens = [];
  TOKEN_RE.lastIndex = 0;
  let pos = 0;
  while (pos < query.length) {
    TOKEN_RE.lastIndex = pos;
    const m = TOKEN_RE.exec(query);
    if (!m || m.index !== pos) {
      throw new QueryError(`Unexpected character at position ${pos}`);
    }
    pos = TOKEN_RE.lastIndex;
    const g = m.groups;

    if (m[0].trim() === "" && !g.lparen && !g.rparen) {
      continue; // whitespace
    }
    if (g.lparen) {
      tokens.push({ kind: "lparen" });
    } else if (g.rparen) {
      tokens.push({ kind: "rparen" });
    } else if (g.field !== undefined) {
      const field = resolveField(g.field);
      let op = g.colon_op || g.bare_op || null;
      op = OP_NORMALIZE[op] || op;
      const raw = g.val;
      if (raw === "*") {
        tokens.push({ kind: "term", term: { field, op: null, value: "", presence: true } });
      } else {
        const value = raw.startsWith('"') ? raw.slice(1, -1) : raw;
        tokens.push({ kind: "term", term: { field, op, value, presence: false } });
      }
    } else if (g.quoted !== undefined) {
      const value = g.quoted.slice(1, -1);
      tokens.push({ kind: "term", term: { field: null, op: null, value, presence: false } });
    } else if (g.word !== undefined) {
      const word = g.word;
      const upper = word.toUpperCase();
      if (OPERATORS.has(upper)) {
        tokens.push({ kind: upper.toLowerCase() });
      } else {
        tokens.push({ kind: "term", term: { field: null, op: null, value: word, presence: false } });
      }
    }
  }
  return tokens;
}

// --- Parser (recursive descent, mirrors conference_agent/web/search.py) ---------------------

class Parser {
  constructor(tokens) {
    this.tokens = tokens;
    this.i = 0;
  }
  peek() {
    return this.i < this.tokens.length ? this.tokens[this.i] : null;
  }
  next() {
    return this.tokens[this.i++];
  }
  parse() {
    if (this.tokens.length === 0) return null;
    const node = this.parseOr();
    if (this.peek() !== null) {
      throw new QueryError("Unbalanced parentheses or trailing tokens");
    }
    return node;
  }
  parseOr() {
    const children = [this.parseAnd()];
    while (this.peek() && this.peek().kind === "or") {
      this.next();
      children.push(this.parseAnd());
    }
    return children.length === 1 ? children[0] : { op: "OR", children };
  }
  parseAnd() {
    const children = [this.parseNot()];
    for (;;) {
      const tok = this.peek();
      if (tok === null || tok.kind === "or" || tok.kind === "rparen") break;
      if (tok.kind === "and") this.next(); // explicit AND, else implicit
      children.push(this.parseNot());
    }
    return children.length === 1 ? children[0] : { op: "AND", children };
  }
  parseNot() {
    if (this.peek() && this.peek().kind === "not") {
      this.next();
      return { not: this.parseNot() };
    }
    return this.parseAtom();
  }
  parseAtom() {
    const tok = this.peek();
    if (tok === null) throw new QueryError("Unexpected end of query");
    if (tok.kind === "lparen") {
      this.next();
      const node = this.parseOr();
      const closing = this.peek();
      if (closing === null || closing.kind !== "rparen") {
        throw new QueryError("Missing closing parenthesis");
      }
      this.next();
      return node;
    }
    if (tok.kind === "term") {
      this.next();
      return { term: tok.term };
    }
    throw new QueryError(`Unexpected token: ${tok.kind}`);
  }
}

// --- Value helpers ---------------------------------------------------------

// SQL `col IS NOT NULL` semantics: present iff not null/undefined. (Empty string
// counts as present, matching SQLAlchemy's isnot(None).)
function isPresent(v) {
  return v !== null && v !== undefined;
}

function ilike(value, needle) {
  if (!isPresent(value)) return false;
  return String(value).toLowerCase().includes(needle.toLowerCase());
}

// Inclusive [lower, upper] ISO-date bounds for a partial date string. ISO dates
// compare lexicographically, so bounds are returned as "YYYY-MM-DD" strings.
// Values that stand for the current date (date fields) or month (month fields).
const NOW_WORDS = new Set(["today", "now"]);

function parseDateBounds(value) {
  if (NOW_WORDS.has(value.trim().toLowerCase())) {
    const d = new Date();
    const today = [
      String(d.getFullYear()).padStart(4, "0"),
      String(d.getMonth() + 1).padStart(2, "0"),
      String(d.getDate()).padStart(2, "0"),
    ].join("-");
    return [today, today];
  }
  const parts = value.split("-");
  const bad = () => new QueryError(`Invalid date: ${JSON.stringify(value)}`);
  const isNum = (s) => /^\d+$/.test(s);
  const pad = (n, w) => String(n).padStart(w, "0");
  if (parts.length === 1) {
    if (!isNum(parts[0])) throw bad();
    const y = pad(parseInt(parts[0], 10), 4);
    return [`${y}-01-01`, `${y}-12-31`];
  }
  if (parts.length === 2) {
    if (!isNum(parts[0]) || !isNum(parts[1])) throw bad();
    const year = parseInt(parts[0], 10);
    const month = parseInt(parts[1], 10);
    if (month < 1 || month > 12) throw bad();
    const lastDay = new Date(year, month, 0).getDate(); // day 0 of next month
    const y = pad(year, 4);
    const mm = pad(month, 2);
    return [`${y}-${mm}-01`, `${y}-${mm}-${pad(lastDay, 2)}`];
  }
  if (parts.length === 3) {
    if (!isNum(parts[0]) || !isNum(parts[1]) || !isNum(parts[2])) throw bad();
    const y = parseInt(parts[0], 10);
    const mo = parseInt(parts[1], 10);
    const d = parseInt(parts[2], 10);
    // Validate via round-trip, matching Python's date() construction.
    const probe = new Date(y, mo - 1, d);
    if (probe.getFullYear() !== y || probe.getMonth() !== mo - 1 || probe.getDate() !== d) {
      throw bad();
    }
    const iso = `${pad(y, 4)}-${pad(mo, 2)}-${pad(d, 2)}`;
    return [iso, iso];
  }
  throw bad();
}

// --- Upcoming / past deadlines (mirror database.upcoming_deadline / past_deadlines)
//
// A deadline has passed once the instant it closes has (calendar.js
// `deadlineInstant`: the end of its stated minute in its zone, else the end of
// the day AoE) when calendar.js is loaded, as in the browser; without it (the
// Node parity tests, matching Python) from the day after the date. `now` is ms.
function localIso(ms) {
  const d = new Date(ms);
  const pad = (n, w = 2) => String(n).padStart(w, "0");
  return `${pad(d.getFullYear(), 4)}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}

function deadlinePassed(row, kind, date, now = Date.now()) {
  const cal = typeof ConferenceCalendar !== "undefined" ? ConferenceCalendar : null;
  if (cal && cal.deadlineInstant) {
    return cal.deadlineInstant(String(date).slice(0, 10), row[`${kind}_time`], row[`${kind}_timezone`]) <= now;
  }
  return String(date).slice(0, 10) < localIso(now);
}

/** The upcoming edition's `kind` deadline while it is still ahead, else null. */
function upcomingDeadline(row, kind, now = Date.now()) {
  const d = row[`upcoming_${kind}_deadline`];
  return isPresent(d) && !deadlinePassed(row, kind, d, now) ? d : null;
}

/**
 * Every known past `kind` deadline (ISO strings), most recent first, without
 * duplicates: the stored history, the prior edition's, and the upcoming one
 * once it has passed.
 */
function pastDeadlines(row, kind, now = Date.now()) {
  const dates = String(row[`${kind}_deadline_history`] || "")
    .split(/[;\n,\s]+/).filter((d) => /^\d{4}-\d{2}-\d{2}$/.test(d));
  const prior = row[`prior_${kind}_deadline`];
  if (isPresent(prior)) dates.push(String(prior).slice(0, 10));
  const up = row[`upcoming_${kind}_deadline`];
  if (isPresent(up) && deadlinePassed(row, kind, up, now)) dates.push(String(up).slice(0, 10));
  return [...new Set(dates)].sort().reverse();
}

// Two editions whose start dates are closer than this are the same edition.
// Mirrors ``SAME_EDITION_DAYS`` in conference_agent/database.py.
const SAME_EDITION_DAYS = 60;
const DAY_MS = 86400000;
const isoDays = (iso) => Date.parse(`${iso}T00:00:00Z`) / DAY_MS;
const cleanLocation = (v) => String(v || "").replace(/\|/g, "/").split(/\s+/).filter(Boolean).join(" ") || null;

/**
 * Every known past edition as {start, end, location} (ISO strings; end and
 * location may be null), most recent first: the stored `edition_history`
 * ("START | END | LOCATION" lines), the prior edition, and the upcoming one
 * once it has ended. A slot wins over a history entry for the same edition.
 * Mirrors ``database.past_editions``.
 */
function pastEditions(row, now = Date.now()) {
  const today = localIso(now);
  const entries = [];
  for (const ed of ["upcoming", "prior"]) {
    const start = row[`${ed}_start_date`];
    if (!isPresent(start)) continue;
    const end = isPresent(row[`${ed}_end_date`]) ? String(row[`${ed}_end_date`]).slice(0, 10) : null;
    if (ed === "upcoming" && !((end || String(start).slice(0, 10)) < today)) continue;
    entries.push({ start: String(start).slice(0, 10), end, location: cleanLocation(row[`${ed}_location`]) });
  }
  for (const line of String(row.edition_history || "").split(/[;\n]/)) {
    const [start = "", end = "", location = ""] = line.split("|").map((x) => x.trim());
    if (!/^\d{4}-\d{2}-\d{2}$/.test(start)) continue;
    entries.push({ start, end: /^\d{4}-\d{2}-\d{2}$/.test(end) ? end : null, location: cleanLocation(location) });
  }
  const merged = [];
  for (const e of entries) {
    const hit = merged.find((m) => Math.abs(isoDays(m.start) - isoDays(e.start)) < SAME_EDITION_DAYS);
    if (hit) {
      if (!hit.end && hit.start === e.start) hit.end = e.end;
      if (!hit.location) hit.location = e.location;
    } else {
      merged.push({ ...e });
    }
  }
  return merged.sort((a, b) => (a.start < b.start ? 1 : a.start > b.start ? -1 : 0));
}

/**
 * The past editions' locations as {first, last, location} (years), newest
 * first; consecutive editions in the same place (case and spacing ignored)
 * are one entry, and an edition with no location ends a run. Mirrors
 * ``database.past_locations``.
 */
function pastLocations(row, now = Date.now()) {
  const groups = [];
  let previous = null;
  for (const e of pastEditions(row, now)) {
    if (!e.location) { previous = null; continue; }
    const key = e.location.toLowerCase();
    const year = Number(e.start.slice(0, 4));
    if (previous === key) groups[groups.length - 1].first = year;
    else groups.push({ first: year, last: year, location: e.location });
    previous = key;
  }
  return groups;
}

function dateValue(row, field) {
  const [first, second] = DATE_FIELDS[field];
  if (first === "upcoming") return upcomingDeadline(row, second);
  if (first === "past") return pastDeadlines(row, second)[0] ?? null;
  const u = row[first];
  return isPresent(u) ? u : row[second] ?? null;
}

const MONTH_NAMES = (() => {
  const full = [
    "january", "february", "march", "april", "may", "june",
    "july", "august", "september", "october", "november", "december",
  ];
  const map = {};
  full.forEach((name, idx) => {
    const num = idx + 1;
    map[name] = num;
    map[name.slice(0, 3)] = num;
  });
  return map;
})();

function parseMonth(value) {
  const token = value.trim().toLowerCase();
  if (NOW_WORDS.has(token)) return new Date().getMonth() + 1;
  if (/^\d+$/.test(token)) {
    const num = parseInt(token, 10);
    if (num >= 1 && num <= 12) return num;
    throw new QueryError(`Month out of range (1-12): ${JSON.stringify(value)}`);
  }
  if (token in MONTH_NAMES) return MONTH_NAMES[token];
  throw new QueryError(`Invalid month: ${JSON.stringify(value)} (use 1-12 or a month name)`);
}

// --- Compiler (AST -> predicate, mirrors conference_agent/web/search.py) --------------------

function compileDateTerm(term) {
  const [lower, upper] = parseDateBounds(term.value);
  const op = term.op || "=";
  return (row) => {
    const v = dateValue(row, term.field);
    if (!isPresent(v)) return false;
    switch (op) {
      case "=": return v >= lower && v <= upper;
      case ">": return v > upper;
      case ">=": return v >= lower;
      case "<": return v < lower;
      case "<=": return v <= upper;
      default: throw new QueryError(`Unsupported operator: ${op}`);
    }
  };
}

// `getValue(row) <op> value` (default `=`), false when the row's value is absent.
function compareTerm(op, value, getValue) {
  op = op || "=";
  if (!["=", ">", ">=", "<", "<="].includes(op)) {
    throw new QueryError(`Unsupported operator: ${op}`);
  }
  return (row) => {
    const v = getValue(row);
    if (!isPresent(v)) return false;
    switch (op) {
      case "=": return v === value;
      case ">": return v > value;
      case ">=": return v >= value;
      case "<": return v < value;
      case "<=": return v <= value;
    }
  };
}

function compileIntTerm(term) {
  const col = INT_FIELDS[term.field];
  return compareTerm(term.op, parseMonth(term.value), (row) => row[col]);
}

/** Parse a count: an integer, optionally with thousands separators or a `k` suffix. */
function parseCount(value) {
  const m = /^(\d+(?:\.\d+)?)(k?)$/.exec(value.trim().toLowerCase().replace(/,/g, ""));
  if (!m || (!m[2] && m[1].includes("."))) {
    throw new QueryError(`Invalid number: ${JSON.stringify(value)} (e.g. 5000, 5,000, or 5k)`);
  }
  return Math.round(parseFloat(m[1]) * (m[2] ? 1000 : 1));
}

function compileNumberTerm(term) {
  const col = NUMBER_FIELDS[term.field];
  return compareTerm(term.op, parseCount(term.value), (row) => row[col]);
}

/** Parse a percentage: a number, optionally followed by `%`. */
function parsePercent(value) {
  const m = /^(\d+(?:\.\d+)?)%?$/.exec(value.trim());
  if (!m) throw new QueryError(`Invalid percentage: ${JSON.stringify(value)} (e.g. 20 or 20%)`);
  return parseFloat(m[1]);
}

function compilePercentTerm(term) {
  const col = PERCENT_FIELDS[term.field];
  return compareTerm(term.op, parsePercent(term.value), (row) => row[col]);
}

function compileSizeRankTerm(term) {
  const rank = SIZE_QUERY_RANK[term.value.trim().toLowerCase()];
  if (rank === undefined) {
    throw new QueryError(
      `Invalid size: ${JSON.stringify(term.value)} (use ${Object.keys(SIZE_QUERY_RANK).join(", ")})`,
    );
  }
  return compareTerm(term.op, rank, (row) => SIZE_QUERY_RANK[row.size] ?? null);
}

function compileRankTerm(term) {
  const [col, order] = RANK_FIELDS[term.field];
  const rank = term.value.trim().toUpperCase();
  if (!(rank in order)) {
    throw new QueryError(
      `Invalid ${term.field} rank: ${JSON.stringify(term.value)} (use ${Object.keys(order).join(", ")})`,
    );
  }
  if (!term.op || term.op === "=") return (row) => (row[col] ?? "") === rank;
  return compareTerm(term.op, order[rank], (row) => order[row[col]] ?? null);
}

function compileBoolTerm(term) {
  const col = BOOL_FIELDS[term.field];
  const key = term.value.trim().toLowerCase();
  if (!Object.prototype.hasOwnProperty.call(BOOL_VALUES, key) || (term.op && term.op !== "=")) {
    throw new QueryError(`Invalid ${term.field} value: ${JSON.stringify(term.value)} (use yes or no)`);
  }
  const value = BOOL_VALUES[key];
  return (row) => row[col] === value;
}

function compileTerm(term) {
  // Presence test: field:*
  if (term.presence) {
    if (term.field in BOOL_FIELDS) {
      const col = BOOL_FIELDS[term.field];
      return (row) => row[col] === true || row[col] === false;
    }
    if (term.field in RANK_FIELDS) {
      const col = RANK_FIELDS[term.field][0];
      return (row) => isPresent(row[col]);
    }
    if (term.field in DATE_FIELDS) return (row) => isPresent(dateValue(row, term.field));
    if (term.field in INT_FIELDS) {
      const col = INT_FIELDS[term.field];
      return (row) => isPresent(row[col]);
    }
    if (term.field in NUMBER_FIELDS) {
      const col = NUMBER_FIELDS[term.field];
      return (row) => isPresent(row[col]);
    }
    if (term.field in PERCENT_FIELDS) {
      const col = PERCENT_FIELDS[term.field];
      return (row) => isPresent(row[col]);
    }
    const cols = TEXT_FIELDS[term.field];
    return (row) => cols.some((c) => isPresent(row[c]));
  }

  // Bare keyword: substring across all bare-search columns.
  if (term.field === null) {
    return (row) => BARE_SEARCH_COLUMNS.some((c) => ilike(row[c], term.value));
  }

  if (term.field in DATE_FIELDS) return compileDateTerm(term);
  if (term.field in INT_FIELDS) return compileIntTerm(term);
  if (term.field in NUMBER_FIELDS) return compileNumberTerm(term);
  if (term.field in PERCENT_FIELDS) return compilePercentTerm(term);
  if (term.field in RANK_FIELDS) return compileRankTerm(term);
  if (term.field in BOOL_FIELDS) return compileBoolTerm(term);
  if (term.field === "size" && term.op) return compileSizeRankTerm(term);

  // Scoped text field.
  const cols = TEXT_FIELDS[term.field];
  return (row) => cols.some((c) => ilike(row[c], term.value));
}

function compile(node) {
  if (node.term !== undefined) return compileTerm(node.term);
  if (node.not !== undefined) {
    const child = compile(node.not);
    return (row) => !child(row);
  }
  if (node.op !== undefined) {
    const compiled = node.children.map(compile);
    if (node.op === "AND") return (row) => compiled.every((p) => p(row));
    return (row) => compiled.some((p) => p(row));
  }
  throw new QueryError("Malformed query tree");
}

/**
 * Compile a query string into a predicate `(row) => boolean`, or `null` if the
 * query is empty (meaning "match everything"). Throws `QueryError` on a malformed
 * query — callers should surface `err.message` like the API's 400 detail.
 */
function buildPredicate(query) {
  if (query === null || query === undefined || query.trim() === "") return null;
  const tokens = tokenize(query);
  const node = new Parser(tokens).parse();
  if (node === null) return null;
  return compile(node);
}

// --- Sorting (mirrors conference_agent/web/app.py _run_search ordering) ---------------------

const SORTABLE = new Set([
  "acronym", "name", "category", "subcategory", "format", "upcoming_location", "size",
  "attendance", "remote_option", "upcoming_start_date", "upcoming_abstract_deadline",
  "upcoming_late_abstract_deadline", "upcoming_paper_deadline", "conference_month",
  "abstract_month", "late_abstract_month", "paper_month",
  "past_abstract_deadline", "past_late_abstract_deadline", "past_paper_deadline",
  "upcoming_decision_deadline", "past_decision_deadline",
  "ccf_rank", "core_rank", "acceptance_rate", "archival",
]);

// The conference-dates sort (and location) falls back to the prior edition's
// value, matching the table.
const DATE_SORT_FALLBACK = {
  upcoming_location: "prior_location",
  upcoming_start_date: "prior_start_date",
};

// The deadline sorts: each Past column on its most recent past deadline. The
// abstract / late abstract / paper "due" columns show the deadline while still
// ahead, else the most recent past one, and sort upcoming deadlines before the
// rows that show only a past one (ascending: soonest first, then the past
// dates). The decision column sorts on its upcoming date only. Mirrors
// ``_DEADLINE_SORT`` in conference_agent/web/app.py.
const DUE_KINDS = ["abstract", "late_abstract", "paper"];
// The date a due column shows: the upcoming deadline, else the most recent past one.
function shownDeadline(row, kind, now = Date.now()) {
  return upcomingDeadline(row, kind, now) ?? pastDeadlines(row, kind, now)[0] ?? null;
}
const DEADLINE_SORT = {};
for (const kind of ["abstract", "late_abstract", "paper", "decision"]) {
  DEADLINE_SORT[`upcoming_${kind}_deadline`] = DUE_KINDS.includes(kind)
    ? (row) => {
      const up = upcomingDeadline(row, kind);
      if (up) return `0${up}`;
      const past = pastDeadlines(row, kind)[0];
      return past ? `1${past}` : null;
    }
    : (row) => upcomingDeadline(row, kind);
  DEADLINE_SORT[`past_${kind}_deadline`] = (row) => pastDeadlines(row, kind)[0] ?? null;
}
// The due columns' month-and-day sort (browser only): the shown date's month and
// day, rolled from `monthStart` / `dayStart` like the month columns, ignoring
// its year, so a deadline from an earlier edition sorts where it falls in the season.
const YEARLESS_SORT = {};
for (const kind of DUE_KINDS) {
  YEARLESS_SORT[`upcoming_${kind}_deadline`] = (row, monthStart, dayStart) => {
    const d = shownDeadline(row, kind);
    if (!d) return null;
    return rollingMonth(Number(String(d).slice(5, 7)), Number(String(d).slice(8, 10)), monthStart, dayStart);
  };
}

// The derived-month sorts break ties on the day of the month of the underlying
// displayed date (upcoming, falling back to prior), so the order is seasonal and
// ignores which year's edition is shown — mirroring the API's tie-breakers.
const MONTH_SORT_TIEBREAKER = {
  abstract_month: ["upcoming_abstract_deadline", "prior_abstract_deadline"],
  late_abstract_month: [
    "upcoming_late_abstract_deadline",
    "prior_late_abstract_deadline",
  ],
  paper_month: ["upcoming_paper_deadline", "prior_paper_deadline"],
  conference_month: ["upcoming_start_date", "prior_start_date"],
};

const NUMERIC_SORT = new Set([
  "attendance", "conference_month", "abstract_month", "late_abstract_month",
  "paper_month", "size", "ccf_rank", "core_rank", "acceptance_rate", "archival",
]);

// Size sorts by magnitude, not alphabetically: ascending is massive -> small.
// Mirrors ``_SIZE_SORT_RANK`` in conference_agent/web/app.py.
const SIZE_SORT_RANK = { massive: 1, large: 2, medium: 3, small: 4 };

// The derived-month sorts roll from today rather than January 1, ranking on the
// month and the day of its underlying date, so ascending lists what comes next
// first (on Oct 15: Oct 15-31, Nov, ..., Sep, Oct 1-14). A month without a day
// counts as the 1st. Mirrors ``_rolling_month`` in conference_agent/web/app.py.
function rollingMonth(month, day, startMonth, startDay) {
  if (!isPresent(month)) return null;
  const d = isPresent(day) ? day : 1;
  return (Number(month) * 31 + d - (startMonth * 31 + startDay) + 372) % 372;
}

// The venue rankings sort best first ascending (A* before A before B).
// Mirrors ``_RANK_SORT`` in conference_agent/web/app.py.
const RANK_SORT = {
  ccf_rank: { A: 1, B: 2, C: 3 },
  core_rank: { "A*": 1, A: 2, B: 3, C: 4 },
};

function coalesce(row, col, fallbackCol) {
  if (col === "size") return SIZE_SORT_RANK[row.size] ?? null;
  if (col in RANK_SORT) return RANK_SORT[col][row[col]] ?? null;
  // Yes before no ascending; unknown last. Mirrors the archival sort in app.py.
  if (col === "archival") return row.archival === true ? 1 : row.archival === false ? 2 : null;
  const v = row[col];
  if (isPresent(v)) return v;
  return fallbackCol ? row[fallbackCol] ?? null : null;
}

// Compare two possibly-null values with NULLs always last (regardless of dir).
function cmpNullsLast(a, b, descending, numeric) {
  const aNull = !isPresent(a);
  const bNull = !isPresent(b);
  if (aNull && bNull) return 0;
  if (aNull) return 1; // nulls last
  if (bNull) return -1;
  let base;
  if (numeric) base = a - b;
  else base = String(a) < String(b) ? -1 : String(a) > String(b) ? 1 : 0;
  return descending ? -base : base;
}

/**
 * Sort rows like the server did: displayed value, NULLs last, then tie-breakers.
 * Month sorts begin at `monthStart` (1-12) and `dayStart` (1-31); with neither
 * given they begin today (local time), with only `monthStart` on its 1st.
 * `yearless` sorts the abstract / late abstract / paper due columns by month
 * and day (from the same start), ignoring the year.
 */
function sortRows(rows, sort, order, monthStart, dayStart, { yearless = false } = {}) {
  if (monthStart === undefined) {
    const now = new Date();
    monthStart = now.getMonth() + 1;
    dayStart = dayStart ?? now.getDate();
  }
  dayStart = dayStart ?? 1;
  if (sort === "location") sort = "upcoming_location"; // former key
  if (!SORTABLE.has(sort)) sort = "upcoming_start_date";
  const descending = order === "desc";
  const fallback = DATE_SORT_FALLBACK[sort];
  const yearlessKey = yearless ? YEARLESS_SORT[sort] : null;
  const numeric = NUMERIC_SORT.has(sort) || Boolean(yearlessKey);
  const tiebreak = MONTH_SORT_TIEBREAKER[sort];
  const day = (row) => {
    const d = coalesce(row, tiebreak[0], tiebreak[1]);
    return isPresent(d) ? Number(String(d).slice(8, 10)) : null;
  };
  const key = yearlessKey
    ? (row) => yearlessKey(row, monthStart, dayStart)
    : tiebreak
    ? (row) => rollingMonth(row[sort], day(row), monthStart, dayStart)
    : DEADLINE_SORT[sort] || ((row) => coalesce(row, sort, fallback));

  return rows.slice().sort((ra, rb) => {
    const a = key(ra);
    const b = key(rb);
    let c = cmpNullsLast(a, b, descending, numeric);
    if (c !== 0) return c;

    // Within a size bucket, order by the attendance figure the bucket comes
    // from, following the size direction (ascending size runs largest first).
    if (sort === "size") {
      c = cmpNullsLast(ra.attendance, rb.attendance, !descending, true);
      if (c !== 0) return c;
    }

    if (sort !== "acronym") {
      const ka = ra.acronym ?? ra.name ?? "";
      const kb = rb.acronym ?? rb.name ?? "";
      c = ka < kb ? -1 : ka > kb ? 1 : 0; // always ascending tie-break
      if (c !== 0) return c;
    }
    return 0;
  });
}

// --- Keyword fallback (browser-only; no counterpart in conference_agent/web/search.py) -------
//
// The boolean language above is exact: every bare word must appear verbatim as a
// substring, so a typo ("radiolgy"), an inflection ("radiological"), or a filler
// word ("conferences in europe") returns nothing. When a query matches no rows,
// or does not parse, the page falls back to `keywordSearch`, a forgiving,
// search-engine-style ranking: each word matches loosely (whole word, prefix,
// shared stem, inside a longer word, or a small typo), rows that
// match more of the words rank first, and a hit in the acronym, name, or
// subcategory counts for more than one in the notes. It is a UI convenience
// only, so it does not affect the parity test or the server API.

// Row column -> weight of a hit in that column.
const KEYWORD_FIELDS = [
  ["acronym", 4],
  ["name", 3],
  ["subcategory", 3],
  ["category", 2],
  ["upcoming_location", 2],
  ["prior_location", 2],
  ["format", 1],
  ["remote_option", 1],
  ["size", 1],
  ["upcoming_cost", 0.5],
  ["prior_cost", 0.5],
  ["deadline_time", 0.5],
  ["abstract_guidelines", 0.5],
  ["paper_guidelines", 0.5],
  ["upcoming_registration", 0.5],
  ["prior_registration", 0.5],
  ["url", 0.5],
  ["notes", 0.5],
];

// Long free-text columns where typo-tolerant matching mostly produces noise.
const KEYWORD_EXACT_ONLY = new Set([
  "notes", "url", "upcoming_registration", "prior_registration",
  "abstract_guidelines", "paper_guidelines",
]);

// Displayed-date columns a four-digit year is checked against.
const KEYWORD_DATE_COLUMNS = [
  "upcoming_start_date", "prior_start_date",
  "upcoming_abstract_deadline", "prior_abstract_deadline",
  "upcoming_late_abstract_deadline", "prior_late_abstract_deadline",
  "upcoming_paper_deadline", "prior_paper_deadline",
  "upcoming_decision_deadline", "prior_decision_deadline",
];

const KEYWORD_DEADLINE_MONTH_COLUMNS = ["abstract_month", "late_abstract_month", "paper_month"];

// Words that say a month in the query means a deadline's month rather than the
// meeting's ("abstracts due in march"). The ones that name no stored value are
// also dropped from the terms; "abstract" and "paper" stay, since they are formats.
const DEADLINE_WORDS = new Set([
  "deadline", "deadlines", "due", "submission", "submissions", "submit", "cfp",
]);
const DEADLINE_HINTS = new Set([...DEADLINE_WORDS, "abstract", "abstracts", "paper", "papers"]);

// A month name scores this much on the month it is not about (a deadline month
// when the query is about the meeting, and vice versa), so "radiology november"
// lists the meetings held in November before those with a November deadline.
const OFF_MONTH_SCORE = 0.6;

/** Whether a keyword query is about deadlines (a month then means a deadline month). */
function isDeadlineQuery(query) {
  return splitWords(String(query || "")).some((w) => DEADLINE_HINTS.has(w));
}

// Filler words dropped from a keyword query (plus the boolean operators).
const STOPWORDS = new Set([
  "a", "an", "the", "and", "or", "not", "of", "in", "on", "at", "for", "to",
  "with", "without", "by", "from", "about", "as", "is", "are", "be", "that",
  "this", "these", "those", "which", "what", "where", "when", "who", "i", "me",
  "my", "we", "our", "you", "your", "any", "all", "some", "find", "show", "list",
  "give", "want", "looking", "look", "need", "near", "held", "conference",
  "conferences", "meeting", "meetings", "event", "events",
]);

// Common shorthand -> the wording used in the data. A term matches if it or any
// of its expansions matches.
const KEYWORD_SYNONYMS = {
  ai: ["artificial intelligence"],
  ml: ["machine learning"],
  nlp: ["natural language processing"],
  cs: ["computer science"],
  online: ["virtual", "hybrid"],
  remote: ["virtual", "hybrid"],
  big: ["large", "massive"],
  major: ["large", "massive"],
  huge: ["massive"],
  enormous: ["massive"],
  tiny: ["small"],
};

function foldText(s) {
  return String(s).normalize("NFD").replace(/[̀-ͯ]/g, "").toLowerCase();
}

function splitWords(s) {
  return foldText(s).split(/[^\p{L}\p{N}]+/u).filter(Boolean);
}

// Optimal-string-alignment edit distance (a transposition costs 1), with an
// early exit once the distance is known to exceed `max`.
function editDistance(a, b, max) {
  if (Math.abs(a.length - b.length) > max) return max + 1;
  let prev2 = null;
  let prev = Array.from({ length: b.length + 1 }, (_, j) => j);
  for (let i = 1; i <= a.length; i++) {
    const cur = [i];
    let rowMin = i;
    for (let j = 1; j <= b.length; j++) {
      const cost = a[i - 1] === b[j - 1] ? 0 : 1;
      let v = Math.min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost);
      if (prev2 && i > 1 && j > 1 && a[i - 1] === b[j - 2] && a[i - 2] === b[j - 1]) {
        v = Math.min(v, prev2[j - 2] + 1);
      }
      cur.push(v);
      if (v < rowMin) rowMin = v;
    }
    if (rowMin > max) return max + 1;
    prev2 = prev;
    prev = cur;
  }
  return prev[b.length];
}

function commonPrefixLength(a, b) {
  const n = Math.min(a.length, b.length);
  let i = 0;
  while (i < n && a[i] === b[i]) i++;
  return i;
}

// How well a single-word term matches one word of the row text, 0 (no match)
// to 1 (the same word).
function wordQuality(term, word, fuzzy) {
  if (term === word) return 1;
  if (term.length < 3) return 0; // "ai", "us": whole-word matches only
  if (word.startsWith(term)) return 0.9; // neuro -> neurology
  const shared = commonPrefixLength(term, word);
  if (shared >= Math.max(4, Math.ceil(0.75 * Math.min(term.length, word.length)))) {
    return 0.8; // radiological ~ radiology, imaging ~ image
  }
  if (term.length >= 4 && word.includes(term)) return 0.7; // informatics in bioinformatics
  // Short words sit too close to unrelated ones ("stats" vs "states"), so typo
  // tolerance starts at six letters.
  if (fuzzy && term.length >= 6) {
    const max = term.length >= 9 ? 2 : 1;
    if (editDistance(term, word, max) <= max) return 0.6; // radiolgy ~ radiology
  }
  return 0;
}

// Per-row tokenized text, computed once per row object.
const KEYWORD_INDEX = new WeakMap();

function keywordIndex(row) {
  let idx = KEYWORD_INDEX.get(row);
  if (!idx) {
    idx = KEYWORD_FIELDS
      .filter(([col]) => isPresent(row[col]) && row[col] !== "")
      .map(([col, weight]) => ({
        weight,
        fuzzy: !KEYWORD_EXACT_ONLY.has(col),
        text: ` ${splitWords(row[col]).join(" ")} `,
        words: [...new Set(splitWords(row[col]))],
      }));
    KEYWORD_INDEX.set(row, idx);
  }
  return idx;
}

// Every field name and alias the boolean grammar accepts; a `field:` prefix in a
// query that fell through to keyword search is dropped rather than searched for.
const KNOWN_FIELD_NAMES = new Set([
  ...Object.keys(TEXT_FIELDS), ...Object.keys(DATE_FIELDS),
  ...Object.keys(INT_FIELDS), ...Object.keys(NUMBER_FIELDS), ...Object.keys(PERCENT_FIELDS),
  ...Object.keys(RANK_FIELDS), ...Object.keys(BOOL_FIELDS),
  ...Object.keys(ALIASES),
]);

/** Split a query into keyword terms: quoted phrases stay whole, filler words drop. */
function keywordTerms(query) {
  const terms = [];
  const seen = new Set();
  const add = (t) => {
    if (!seen.has(t)) {
      seen.add(t);
      terms.push(t);
    }
  };
  let rest = String(query || "").replace(/"([^"]*)"/g, (_, phrase) => {
    const words = splitWords(phrase);
    if (words.length) add(words.join(" "));
    return " ";
  });
  rest = rest.replace(/([A-Za-z_]\w*)\s*:/g, (m, name) =>
    KNOWN_FIELD_NAMES.has(name.toLowerCase()) ? " " : ` ${name} `
  );
  for (const word of splitWords(rest)) {
    if (STOPWORDS.has(word) || DEADLINE_WORDS.has(word)) continue;
    if (/^\d+$/.test(word) && !/^(19|20)\d\d$/.test(word)) continue; // "06" of a date
    if (word.length < 2) continue;
    add(word);
  }
  return terms;
}

// Best weighted match of one term anywhere in the row, 0 if none.
function termScore(term, row, deadlineQuery) {
  const idx = keywordIndex(row);
  const alternatives = [term, ...(KEYWORD_SYNONYMS[term] || [])];
  let best = 0;
  for (const alt of alternatives) {
    const isPhrase = alt.includes(" ");
    for (const field of idx) {
      if (field.weight <= best) continue; // cannot beat the best hit so far
      let q = 0;
      if (isPhrase) {
        if (field.text.includes(` ${alt} `)) q = 1;
        else if (field.text.includes(alt)) q = 0.8;
      } else {
        for (const word of field.words) {
          q = Math.max(q, wordQuality(alt, word, field.fuzzy));
          if (q === 1) break;
        }
      }
      best = Math.max(best, q * field.weight);
    }
  }
  if (/^(19|20)\d\d$/.test(term) &&
      KEYWORD_DATE_COLUMNS.some((c) => isPresent(row[c]) && String(row[c]).startsWith(term))) {
    best = Math.max(best, 1);
  }
  const month = MONTH_NAMES[term];
  if (month !== undefined) {
    const onMeeting = row.conference_month === month;
    const onDeadline = KEYWORD_DEADLINE_MONTH_COLUMNS.some((c) => row[c] === month);
    const primary = deadlineQuery ? onDeadline : onMeeting;
    const secondary = deadlineQuery ? onMeeting : onDeadline;
    if (primary) best = Math.max(best, 1);
    else if (secondary) best = Math.max(best, OFF_MONTH_SCORE);
  }
  return best;
}

/**
 * Forgiving keyword ranking over `rows`. Returns `[{row, matched, score}]` for
 * rows matching at least half as many of the query's terms as the best row does,
 * most relevant first (more terms matched, then a higher score). Terms that match
 * few rows weigh more than ones that match many, as in a search engine; among
 * equally relevant rows the larger meeting (by attendance) comes first. Returns
 * an empty array when the query has no usable terms.
 */
function keywordSearch(query, rows) {
  const terms = keywordTerms(query);
  if (terms.length === 0) return [];
  const deadlineQuery = isDeadlineQuery(query);
  const perRow = rows.map((row) => terms.map((t) => termScore(t, row, deadlineQuery)));
  const idf = terms.map((_, i) => {
    const df = perRow.filter((scores) => scores[i] > 0).length;
    return df ? Math.log(1 + rows.length / df) : 0;
  });
  const hits = [];
  perRow.forEach((scores, r) => {
    const matched = scores.filter((s) => s > 0).length;
    if (matched === 0) return;
    const score = scores.reduce((sum, s, i) => sum + s * idf[i], 0);
    hits.push({ row: rows[r], matched, score });
  });
  const bestMatched = hits.reduce((m, h) => Math.max(m, h.matched), 0);
  const minMatched = Math.ceil(bestMatched / 2);
  return hits
    .filter((h) => h.matched >= minMatched)
    .sort((a, b) => b.matched - a.matched || b.score - a.score ||
      (Number(b.row.attendance) || 0) - (Number(a.row.attendance) || 0));
}

/**
 * "Did you mean": the query with each word that looks like a mistyped
 * conference acronym replaced by that acronym, or null when no word does.
 *
 * A word qualifies when it has at least three characters, contains no field or
 * operator syntax, matches no stored acronym exactly, is not a word in any
 * series' name, field, or location, and is within one edit
 * (two for words of six or more characters) of an acronym; the closest wins
 * (ties go to a transposition, then a dropped letter, then the larger meeting
 * by attendance). The page offers this only
 * when the exact search matched nothing.
 */
function suggestAcronym(query, rows) {
  const key = (s) => foldText(s).replace(/[^\p{L}\p{N}]/gu, "");
  const acronyms = new Map(); // key -> {text, attendance}
  for (const r of rows) {
    const text = String(r.acronym || "").trim();
    const k = key(text);
    if (k.length < 2) continue;
    const att = Number(r.attendance) || 0;
    const prev = acronyms.get(k);
    if (!prev || att > prev.attendance) acronyms.set(k, { text, attendance: att });
  }
  // Words used in the catalog's names, fields, and places are real words.
  const vocab = new Set();
  for (const r of rows) {
    for (const f of ["name", "subcategory", "category", "upcoming_location", "prior_location"]) {
      for (const w of splitWords(r[f] || "")) vocab.add(w);
    }
  }
  let changed = false;
  const words = String(query).split(/(\s+)/).map((w) => {
    if (!w.trim() || /[:<>=()"*]/.test(w) || /^(and|or|not)$/i.test(w)) return w;
    const k = key(w);
    if (k.length < 3 || acronyms.has(k) || vocab.has(k) || /^\d+$/.test(k)) return w;
    const max = k.length >= 6 ? 2 : 1;
    // Among equally close acronyms, prefer the same letters reordered (a
    // transposition), then one the word is missing letters from.
    const sorted = (t) => [...t].sort().join("");
    const isSubsequence = (t, of) => { let i = 0; for (const c of of) if (c === t[i]) i++; return i === t.length; };
    const rank = (ak) => (sorted(ak) === sorted(k) ? 2 : isSubsequence(k, ak) ? 1 : 0);
    let best = null;
    for (const [ak, a] of acronyms) {
      const d = editDistance(k, ak, max);
      if (d > max) continue;
      const cand = { d, a, r: rank(ak) };
      if (!best || d < best.d || (d === best.d && (cand.r > best.r
        || (cand.r === best.r && a.attendance > best.a.attendance)))) best = cand;
    }
    if (!best) return w;
    changed = true;
    return best.a.text;
  });
  return changed ? words.join("") : null;
}

// Browser global + CommonJS export (for the Node-based tests).
if (typeof module !== "undefined" && module.exports) {
  module.exports = {
    buildPredicate, sortRows, keywordSearch, keywordTerms, QueryError,
    upcomingDeadline, pastDeadlines, shownDeadline, suggestAcronym,
    pastEditions, pastLocations,
  };
} else {
  window.ConferenceSearch = {
    buildPredicate, sortRows, keywordSearch, keywordTerms, QueryError,
    upcomingDeadline, pastDeadlines, shownDeadline, suggestAcronym,
    pastEditions, pastLocations,
  };
}
