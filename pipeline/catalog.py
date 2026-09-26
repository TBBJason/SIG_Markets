"""Build the Polymarket catalog: every 2026 party-winner market, mapped by strict templates.

    python -m pipeline.catalog            # fetch live, write the generated seed files
    python -m pipeline.catalog --check    # fetch live, print the report, write nothing

This replaces hand-typing ~1,000 mapping rows, WITHOUT switching to fuzzy
matching. A market is auto-mapped only if ALL of these hold:
  1. its event title is exactly "<place> <office> Election Winner"
  2. its question fully matches one known wording template
  3. the place and office parsed from the question AGREE with the event title
  4. it is live (not a placeholder, not closed)
  5. no other market produces the same question_key (ambiguity -> review)
  6. it isn't excluded or already handled by a manual mapping
Anything else lands in seeds/catalog/polymarket_review.csv with a reason, for a
human to decide. Machine proposes, human decides, now at scale.

Files WRITTEN (generated; never hand-edit, the next run overwrites them):
    seeds/questions/polymarket_catalog.csv
    seeds/mappings/polymarket.catalog.csv
    seeds/catalog/polymarket_review.csv
Files READ (hand-written):
    seeds/catalog/polymarket_exclude.csv       market ids to never auto-map
    seeds/mappings/polymarket.manual.csv       manual mappings win over generated

Output is sorted, so re-running on unchanged data produces a byte-identical
file. Every git diff is then a real change: a new market, a price-template
change, or a rules-text edit (rules hashes are kept in `notes`).
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

from pipeline.seed import SEEDS_DIR, read_csv
from pipeline.sources import polymarket

CYCLE = 2026
ELECTION_DAY = "2026-11-03"

QUESTIONS_OUT = SEEDS_DIR / "questions" / "polymarket_catalog.csv"
MAPPINGS_OUT = SEEDS_DIR / "mappings" / "polymarket.catalog.csv"
REVIEW_OUT = SEEDS_DIR / "catalog" / "polymarket_review.csv"
EXCLUDE_IN = SEEDS_DIR / "catalog" / "polymarket_exclude.csv"
MANUAL_MAPPINGS_IN = SEEDS_DIR / "mappings" / "polymarket.manual.csv"

QUESTION_COLS = ["question_key", "race_key", "cycle", "state", "office", "district",
                 "party", "title", "resolves_on"]
MAPPING_COLS = ["external_id", "question_key", "yes_means_yes", "notes"]
# No prices here on purpose: they change every minute, so they'd turn every
# regeneration into a noisy diff. Use `pipeline.discover` to see live prices.
REVIEW_COLS = ["reason", "event_id", "event_title", "market_id", "question", "group_item_title"]

STATE_CODES = {
    "Alabama": "AL", "Alaska": "AK", "Arizona": "AZ", "Arkansas": "AR", "California": "CA",
    "Colorado": "CO", "Connecticut": "CT", "Delaware": "DE", "Florida": "FL", "Georgia": "GA",
    "Hawaii": "HI", "Idaho": "ID", "Illinois": "IL", "Indiana": "IN", "Iowa": "IA",
    "Kansas": "KS", "Kentucky": "KY", "Louisiana": "LA", "Maine": "ME", "Maryland": "MD",
    "Massachusetts": "MA", "Michigan": "MI", "Minnesota": "MN", "Mississippi": "MS",
    "Missouri": "MO", "Montana": "MT", "Nebraska": "NE", "Nevada": "NV", "New Hampshire": "NH",
    "New Jersey": "NJ", "New Mexico": "NM", "New York": "NY", "North Carolina": "NC",
    "North Dakota": "ND", "Ohio": "OH", "Oklahoma": "OK", "Oregon": "OR", "Pennsylvania": "PA",
    "Rhode Island": "RI", "South Carolina": "SC", "South Dakota": "SD", "Tennessee": "TN",
    "Texas": "TX", "Utah": "UT", "Vermont": "VT", "Virginia": "VA", "Washington": "WA",
    "West Virginia": "WV", "Wisconsin": "WI", "Wyoming": "WY",
    "District of Columbia": "DC", "Guam": "GU", "Puerto Rico": "PR",
    "U.S. Virgin Islands": "VI", "American Samoa": "AS", "Northern Mariana Islands": "MP",
}
VALID_CODES = set(STATE_CODES.values())

# office label as it appears in event titles -> (office column value, key code)
OFFICES = {
    "Senate": ("SENATE", "SEN"),
    "Governor": ("GOVERNOR", "GOV"),
    "Lieutenant Governor": ("LIEUTENANT_GOVERNOR", "LTGOV"),
    "Attorney General": ("ATTORNEY_GENERAL", "AG"),
    "Secretary of State": ("SECRETARY_OF_STATE", "SOS"),
    "House": ("HOUSE", "HOUSE"),
}
# the many ways questions word an office -> canonical event-title label
OFFICE_WORDING = {
    "Senate": "Senate", "governor": "Governor", "Governor": "Governor",
    "gubernatorial": "Governor", "Lieutenant Governor": "Lieutenant Governor",
    "Attorney General": "Attorney General", "Secretary of State": "Secretary of State",
    "House": "House",
}
PARTIES = {
    "the Democrats": "DEM", "Democratic": "DEM",
    "the Republicans": "REP", "Republican": "REP",
    "an independent": "IND", "an Independent": "IND",
}
PARTY_TITLE = {"DEM": "the Democratic Party", "REP": "the Republican Party", "IND": "an independent"}

EVENT_TITLE_RE = re.compile(
    r"^(?P<where>.+?) (?P<office>Senate|Governor|Lieutenant Governor|Attorney General"
    r"|Secretary of State|House) Election Winner$"
)
# Every wording Polymarket uses for a party-winner market. Fully anchored
# (^...$): a question matches the WHOLE template or not at all. `where` is
# non-greedy so "Georgia Lieutenant Governor" splits as Georgia + Lieutenant Governor.
QUESTION_TEMPLATES = [
    re.compile(r"^Will (?P<party>the Democrats|the Republicans|an [Ii]ndependent) win the "
               r"(?P<where>.+?) (?P<office>Senate|governor|Secretary of State) race in 2026\?$"),
    re.compile(r"^Will the (?P<party>Democratic|Republican) Party candidate win the 2026 "
               r"(?P<where>.+?) (?P<office>Governor|gubernatorial|Lieutenant Governor"
               r"|Attorney General|Secretary of State) election\?$"),
    re.compile(r"^Will the (?P<party>Democratic|Republican) Party win the "
               r"(?P<where>[A-Z]{2}-(?:\d{2}|AL)) (?P<office>House) seat\?$"),
]
DISTRICT_RE = re.compile(r"^(?P<state>[A-Z]{2})-(?P<district>\d{2}|AL)$")


# ---------------------------------------------------------------------------
# rules fingerprints
# ---------------------------------------------------------------------------

_STATE_NAMES_RE = re.compile("|".join(sorted(map(re.escape, STATE_CODES), key=len, reverse=True)))


def rules_hash(description: str) -> str:
    """Fingerprint of the exact rules text. ANY edit changes it, and since it
    is stored in mapping notes, a rules change shows up as a git diff."""
    return hashlib.sha1((description or "").encode()).hexdigest()[:8]


def rules_template(description: str) -> str:
    """Fingerprint with places/parties/names blanked out: two markets with the
    same template have the same rules apart from WHICH race they are about."""
    d = _STATE_NAMES_RE.sub("<ST>", description or "")
    d = re.sub(r"\b[A-Z]{2}-(\d{2}|AL)\b", "<DIST>", d)
    d = re.sub(r"(Democratic|Republican|Democrats?|Republicans?|an [Ii]ndependent)", "<P>", d)
    d = re.sub(r"\([^)]*\)", "", d)          # "(D)", "(R)" candidate tags
    d = re.sub(r"\s+", " ", d).strip()
    return hashlib.sha1(d.encode()).hexdigest()[:6]


# ---------------------------------------------------------------------------
# classification: pure functions
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Place:
    state: str                  # 'RI'
    name: str                   # 'Rhode Island'  or 'AZ-01' for House
    district: Optional[str]     # '01', 'AL', or None for statewide


def parse_place(where: str, office_label: str) -> Optional[Place]:
    if office_label == "House":
        m = DISTRICT_RE.match(where)
        if not m or m.group("state") not in VALID_CODES:
            return None
        return Place(m.group("state"), where, m.group("district"))
    code = STATE_CODES.get(where)
    return Place(code, where, None) if code else None


def parse_event(event: dict) -> Optional[Tuple[Place, str]]:
    """(place, office_label) if the event is a party-winner event, else None."""
    m = EVENT_TITLE_RE.match((event.get("title") or "").strip())
    if not m:
        return None
    place = parse_place(m.group("where"), m.group("office"))
    return (place, m.group("office")) if place else None


def build_rows(place: Place, office_label: str, party: str) -> Tuple[str, dict]:
    office, code = OFFICES[office_label]
    if office_label == "House":
        race_key = f"{CYCLE}-{place.state}-HOUSE-{place.district}"
        title = f"Will {PARTY_TITLE[party]} win the {place.name} House seat?"
    else:
        race_key = f"{CYCLE}-{place.state}-{code}"
        title = f"Will {PARTY_TITLE[party]} win the {place.name} {office_label}?"
    question_key = f"{race_key}-{party}"
    return question_key, {
        "question_key": question_key, "race_key": race_key, "cycle": str(CYCLE),
        "state": place.state, "office": office, "district": place.district or "",
        "party": party, "title": title, "resolves_on": ELECTION_DAY,
    }


def classify(event: dict, market: dict) -> Union[Tuple[str, dict], str]:
    """Return (question_key, question_row) for an auto-mappable market,
    or a human-readable reason string explaining why it isn't."""
    parsed = parse_event(event)
    if parsed is None:
        return "event title is not in '<place> <office> Election Winner' format"
    place, office_label = parsed

    if market.get("closed"):
        return "market is closed"
    question = market.get("question") or ""
    for template in QUESTION_TEMPLATES:
        m = template.match(question)
        if m:
            break
    else:
        return "question wording matches no template (e.g. a named candidate)"

    q_office = OFFICE_WORDING[m.group("office")]
    q_place = parse_place(m.group("where"), q_office)
    if q_office != office_label or q_place != place:
        return f"question ({m.group('where')} {q_office}) disagrees with event ({place.name} {office_label})"
    return build_rows(place, office_label, PARTIES[m.group("party")])


# ---------------------------------------------------------------------------
# catalog assembly
# ---------------------------------------------------------------------------

def _review(reason: str, event: dict, market: dict) -> dict:
    return {
        "reason": reason, "event_id": str(event.get("id")),
        "event_title": (event.get("title") or "").strip(), "market_id": str(market.get("id")),
        "question": market.get("question") or "", "group_item_title": market.get("groupItemTitle") or "",
    }


def build_catalog(events: List[dict]) -> Dict:
    excluded = {r["external_id"] for r in read_csv(EXCLUDE_IN)} if EXCLUDE_IN.exists() else set()
    manual = read_csv(MANUAL_MAPPINGS_IN) if MANUAL_MAPPINGS_IN.exists() else []
    manual_ids = {r["external_id"] for r in manual}
    manual_keys = {r["question_key"] for r in manual}

    candidates: Dict[str, List[Tuple[dict, dict, dict]]] = defaultdict(list)  # key -> [(q, event, market)]
    review: List[dict] = []
    seen_market_ids = set()
    placeholders = 0
    live_by_race: Dict[str, int] = Counter()   # live markets per winner event

    for event in events:
        title = (event.get("title") or "").strip()
        is_winner_event = parse_event(event) is not None
        # Only winner-style events are in scope. Near-misses (e.g. "... Election
        # Winner (Individual)") go to review; margins/turnout/county are ignored.
        if not is_winner_event and "Election Winner" not in title:
            continue
        for market in event.get("markets", []):
            seen_market_ids.add(str(market["id"]))
            if polymarket.is_placeholder(market):
                placeholders += 1
                continue
            live_by_race[str(event["id"])] += 1
            mid = str(market["id"])
            if mid in excluded:
                review.append(_review("excluded by polymarket_exclude.csv", event, market))
                continue
            if mid in manual_ids:
                continue  # a human already decided; manual file owns it
            result = classify(event, market)
            if isinstance(result, str):
                review.append(_review(result, event, market))
                continue
            key, q = result
            if key in manual_keys:
                review.append(_review(f"{key} already mapped manually to another market", event, market))
                continue
            candidates[key].append((q, event, market))

    questions: Dict[str, dict] = {}
    mappings: Dict[str, dict] = {}
    for key, hits in candidates.items():
        if len(hits) > 1:  # uniqueness as an ambiguity detector
            for _, event, market in hits:
                review.append(_review(f"ambiguous: {len(hits)} markets produce {key}", event, market))
            continue
        q, event, market = hits[0]
        questions[key] = q
        mappings[str(market["id"])] = {
            "external_id": str(market["id"]), "question_key": key, "yes_means_yes": "true",
            "notes": (f"event={event.get('slug')}; rules={rules_hash(market.get('description'))}; "
                      f"template={rules_template(market.get('description'))}"),
        }

    # Carry forward previously generated mappings whose events no longer show
    # up (they closed after resolving). Without this, the day a race resolves
    # its mapping would vanish and we'd never record the final price.
    carried = 0
    if MAPPINGS_OUT.exists() and QUESTIONS_OUT.exists():
        old_q = {r["question_key"]: r for r in read_csv(QUESTIONS_OUT)}
        for row in read_csv(MAPPINGS_OUT):
            mid, key = row["external_id"], row["question_key"]
            if mid in seen_market_ids or mid in mappings or mid in excluded or mid in manual_ids:
                continue
            if key in questions or key in manual_keys or key not in old_q:
                continue
            notes = row["notes"] if "carried-forward" in row["notes"] else row["notes"] + "; carried-forward"
            mappings[mid] = {**row, "notes": notes}
            questions[key] = old_q[key]
            carried += 1

    mapped_per_event = Counter(
        str(e["id"]) for e in events for m in e.get("markets", [])
        if str(m["id"]) in mappings or str(m["id"]) in manual_ids
    )
    incomplete = sorted(
        (e.get("title") or "").strip() for e in events
        if parse_event(e) and 0 < mapped_per_event[str(e["id"])] < live_by_race[str(e["id"])]
    )
    return {
        "questions": sorted(questions.values(), key=lambda r: r["question_key"]),
        "mappings": sorted(mappings.values(), key=lambda r: r["question_key"]),
        "review": sorted(review, key=lambda r: (r["reason"], r["event_title"], r["market_id"])),
        "placeholders": placeholders, "carried": carried, "incomplete": incomplete,
    }


def write_csv(path: Path, cols: List[str], rows: List[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols, lineterminator="\n")
        w.writeheader()
        w.writerows({c: r.get(c, "") for c in cols} for r in rows)


def report(cat: Dict, n_events: int) -> None:
    qs, ms = cat["questions"], cat["mappings"]
    races = {q["race_key"] for q in qs}
    print(f"Scanned {n_events} open midterm events; skipped {cat['placeholders']} placeholder markets.")
    print(f"Auto-mapped {len(ms)} markets -> {len(qs)} questions across {len(races)} races "
          f"({cat['carried']} carried forward).\n")
    by_office = defaultdict(lambda: [set(), 0])
    for q in qs:
        by_office[q["office"]][0].add(q["race_key"])
        by_office[q["office"]][1] += 1
    print(f"{'office':22} {'races':>6} {'questions':>10}")
    for office, (rk, n) in sorted(by_office.items()):
        print(f"{office:22} {len(rk):>6} {n:>10}")
    templates = defaultdict(Counter)
    for m in ms:
        tpl = m["notes"].split("template=")[-1].split(";")[0]
        templates[m["question_key"].split("-")[2]][tpl] += 1
    print("\nrules templates per office (variants = rules worth reading once):")
    for office, c in sorted(templates.items()):
        print(f"  {office:6} " + ", ".join(f"{t}x{n}" for t, n in c.most_common()))
    reasons = Counter(r["reason"].split(":")[0] for r in cat["review"])
    print(f"\n{len(cat['review'])} live markets need a human decision -> {REVIEW_OUT.relative_to(SEEDS_DIR.parent)}")
    for reason, n in reasons.most_common():
        print(f"  {n:4}  {reason}")
    if cat["incomplete"]:
        print(f"\n{len(cat['incomplete'])} races are only PARTLY mapped (race sums won't reach 1 until reviewed):")
        for t in cat["incomplete"]:
            print(f"  - {t}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Generate Polymarket mappings from strict templates.")
    parser.add_argument("--check", action="store_true", help="report only; write nothing")
    args = parser.parse_args(argv)

    events = polymarket.fetch_midterm_events()
    cat = build_catalog(events)
    report(cat, len(events))
    if args.check:
        print("\n--check: nothing written.")
        return
    write_csv(QUESTIONS_OUT, QUESTION_COLS, cat["questions"])
    write_csv(MAPPINGS_OUT, MAPPING_COLS, cat["mappings"])
    write_csv(REVIEW_OUT, REVIEW_COLS, cat["review"])
    print("\nWrote generated seed files. Review the git diff, then run `python -m pipeline.seed`.")


if __name__ == "__main__":
    main()
