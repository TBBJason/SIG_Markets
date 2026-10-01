"""Build the Kalshi catalog: map Kalshi party-winner markets onto OUR questions.

    python -m pipeline.catalog_kalshi            # fetch live, write generated seed files
    python -m pipeline.catalog_kalshi --check    # report only, write nothing

Same philosophy as pipeline.catalog (Polymarket): strict, fully anchored
templates, never fuzzy matching. A Kalshi market is auto-mapped only if ALL hold:
  1. its event ticker ends in "-26" (the 2026 cycle) and its title is exactly
     "<place> <office> winner?"
  2. its rules_primary text fully matches one known resolution template
  3. place and office from the rules AGREE with the event title
  4. the party from the rules AGREES with the ticker suffix (-D / -R)
  5. it is live (status == active) and no other market yields the same key
  6. it isn't excluded or already mapped by hand (kalshi.manual.csv)

The question_keys are the ones Polymarket already uses (2026-WY-SEN-REP,
2026-WI-HOUSE-03-DEM, ...), so a Kalshi quote and a Polymarket quote for the
same race land on the same question and can be compared directly. Races only
Kalshi lists get new questions in seeds/questions/kalshi_catalog.csv.

Resolution-rule note (read once): Kalshi resolves on who is SWORN IN /
INAUGURATED, Polymarket on who WINS the election. They differ only if the
winner never takes office (death, a contested result, a party switch before
swearing-in). Close enough to compare; the template hash in `notes` records
which wording each mapping relies on.

Files WRITTEN (generated; never hand-edit):
    seeds/questions/kalshi_catalog.csv
    seeds/mappings/kalshi.catalog.csv
    seeds/catalog/kalshi_review.csv
Files READ (hand-written):
    seeds/catalog/kalshi_exclude.csv
    seeds/mappings/kalshi.manual.csv
"""

from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict
from typing import Dict, List, Optional, Tuple, Union

from pipeline.catalog import (
    QUESTION_COLS, MAPPING_COLS, Place, build_rows, parse_place, rules_hash, write_csv,
)
from pipeline.seed import SEEDS_DIR, read_csv
from pipeline.sources import kalshi

QUESTIONS_OUT = SEEDS_DIR / "questions" / "kalshi_catalog.csv"
MAPPINGS_OUT = SEEDS_DIR / "mappings" / "kalshi.catalog.csv"
REVIEW_OUT = SEEDS_DIR / "catalog" / "kalshi_review.csv"
EXCLUDE_IN = SEEDS_DIR / "catalog" / "kalshi_exclude.csv"
MANUAL_MAPPINGS_IN = SEEDS_DIR / "mappings" / "kalshi.manual.csv"
REVIEW_COLS = ["reason", "event_ticker", "event_title", "ticker", "yes_sub_title", "rules"]

EVENT_TITLE_RE = re.compile(
    r"^(?P<where>.+?) (?P<office>Senate|Governor|Lieutenant Governor|Attorney General"
    r"|Secretary of State|House) winner\?$"
)
# Minnesota's Democrats are the DFL; Kalshi writes "Democratic (DFL)".
P = r"(?P<party>Democratic|Republican)(?: \(DFL\))?"
# Every resolution wording Kalshi uses for a 2026 party-winner market, by office.
RULES_TEMPLATES: List[Tuple[str, re.Pattern]] = [
    ("House", re.compile(rf"^If the House member sworn in for (?P<where>[A-Z]{{2}}-(?:\d{{2}}|AL)) for the "
                         rf"term beginning in 2027 is a member of the {P} [Pp]arty, then the market resolves to Yes\.$")),
    ("Senate", re.compile(rf"^If a representative of the {P} party is sworn in as a Senator of "
                          r"(?P<where>.+?) for the term beginning in 2027, then the market resolves to Yes\.$")),
    ("Governor", re.compile(rf"^If a representative of the {P} party is inaugurated as the governor of "
                            r"(?P<where>.+?) pursuant to the 2026 election, then the market resolves to Yes\.$")),
    ("Attorney General", re.compile(rf"^If a representative of the {P} party is sworn in as the Attorney "
                                    r"General of (?P<where>.+?) for the term beginning in 2027, then the market resolves to Yes\.$")),
    ("Lieutenant Governor", re.compile(rf"^If a representative of the {P} party is sworn in as the Lieutenant "
                                       r"Governor of (?P<where>.+?) for the term beginning in 2027, then the market resolves to Yes\.$")),
    ("Secretary of State", re.compile(rf"^If a representative of the {P} party is elected the Secretary of "
                                      r"State of (?P<where>.+?) in the 2026 election, then the market resolves to Yes\.$")),
]
PARTY_CODE = {"Democratic": "DEM", "Republican": "REP"}
SUFFIX_PARTY = {"D": "DEM", "DEM": "DEM", "R": "REP", "GOP": "REP"}


def parse_event(event: dict) -> Optional[Tuple[Place, str]]:
    if not str(event.get("event_ticker", "")).endswith("-26"):
        return None
    m = EVENT_TITLE_RE.match((event.get("title") or "").strip())
    if not m:
        return None
    place = parse_place(m.group("where"), m.group("office"))
    return (place, m.group("office")) if place else None


def classify(event: dict, market: dict) -> Union[Tuple[str, dict, int], str]:
    parsed = parse_event(event)
    if parsed is None:
        return "event is not a 2026 '<place> <office> winner?' event"
    place, office_label = parsed
    if not kalshi.is_live(market):
        return f"market status is {market.get('status')}"
    rules = (market.get("rules_primary") or "").strip()
    for idx, (r_office, template) in enumerate(RULES_TEMPLATES):
        m = template.match(rules)
        if m:
            break
    else:
        return "rules wording matches no template (e.g. a named candidate)"
    r_place = parse_place(m.group("where"), r_office)
    if r_office != office_label or r_place != place:
        return f"rules ({m.group('where')} {r_office}) disagree with event ({place.name} {office_label})"
    party = PARTY_CODE[m.group("party")]
    suffix = market["ticker"].rsplit("-", 1)[-1]
    if SUFFIX_PARTY.get(suffix) != party:
        return f"ticker suffix -{suffix} disagrees with rules party {party}"
    key, q = build_rows(place, office_label, party)
    return key, q, idx


def _review(reason: str, event: dict, market: dict) -> dict:
    return {
        "reason": reason, "event_ticker": event.get("event_ticker"),
        "event_title": (event.get("title") or "").strip(), "ticker": market.get("ticker"),
        "yes_sub_title": market.get("yes_sub_title") or "",
        "rules": (market.get("rules_primary") or "").replace("\n", " ")[:300],
    }


def _other_questions() -> Dict[str, dict]:
    """Questions defined by every OTHER questions/*.csv (Polymarket, manual)."""
    out = {}
    for path in sorted((SEEDS_DIR / "questions").glob("*.csv")):
        if path != QUESTIONS_OUT:
            out.update({r["question_key"]: r for r in read_csv(path)})
    return out


def build_catalog(events: List[dict]) -> Dict:
    excluded = {r["external_id"] for r in read_csv(EXCLUDE_IN)} if EXCLUDE_IN.exists() else set()
    manual = read_csv(MANUAL_MAPPINGS_IN) if MANUAL_MAPPINGS_IN.exists() else []
    manual_ids = {r["external_id"] for r in manual}
    manual_keys = {r["question_key"] for r in manual}
    existing = _other_questions()

    candidates: Dict[str, List[Tuple[dict, dict, dict, int]]] = defaultdict(list)
    review: List[dict] = []
    for event in events:
        in_scope = parse_event(event) is not None
        # Near-misses = 2026 events about one of OUR offices that don't fit the
        # template, e.g. "California Governor winner? (Person)". County judges etc. are ignored.
        title = event.get("title") or ""
        near_miss = (str(event.get("event_ticker", "")).endswith("-26") and "winner" in title
                     and re.search(r"\b(Senate|Governor|House|Attorney General|Secretary of State)\b", title)
                     and not re.search(r"\b(State Senate|State House|House of Representatives|County)\b", title))
        if not (in_scope or near_miss):
            continue  # margins, turnout, county races: not our questions
        for market in event.get("markets", []):
            t = market["ticker"]
            if t in excluded:
                review.append(_review("excluded by kalshi_exclude.csv", event, market))
                continue
            if t in manual_ids:
                continue
            result = classify(event, market)
            if isinstance(result, str):
                if kalshi.is_live(market):
                    review.append(_review(result, event, market))
                continue
            key, q, idx = result
            if key in manual_keys:
                review.append(_review(f"{key} already mapped manually", event, market))
                continue
            candidates[key].append((q, event, market, idx))

    new_questions: Dict[str, dict] = {}
    mappings: Dict[str, dict] = {}
    for key, hits in candidates.items():
        if len(hits) > 1:
            for _, event, market, _ in hits:
                review.append(_review(f"ambiguous: {len(hits)} markets produce {key}", event, market))
            continue
        q, event, market, idx = hits[0]
        if key not in existing:
            new_questions[key] = q
        mappings[market["ticker"]] = {
            "external_id": market["ticker"], "question_key": key, "yes_means_yes": "true",
            "notes": (f"event={event['event_ticker']}; rules={rules_hash(market.get('rules_primary'))}; "
                      f"template=kalshi-{RULES_TEMPLATES[idx][0].replace(' ', '_').lower()}"),
        }

    # Carry forward earlier mappings whose events dropped out of the open list
    # (they closed): otherwise we'd lose the final pre-resolution prices.
    seen = {m["ticker"] for e in events for m in e.get("markets", [])}
    carried = 0
    if MAPPINGS_OUT.exists():
        old_q = {r["question_key"]: r for r in read_csv(QUESTIONS_OUT)} if QUESTIONS_OUT.exists() else {}
        taken = {m["question_key"] for m in mappings.values()} | manual_keys
        for row in read_csv(MAPPINGS_OUT):
            t, key = row["external_id"], row["question_key"]
            if t in seen or t in mappings or t in excluded or t in manual_ids or key in taken:
                continue
            if key not in existing and key not in old_q:
                continue
            if key in old_q and key not in existing:
                new_questions[key] = old_q[key]
            notes = row["notes"] if "carried-forward" in row["notes"] else row["notes"] + "; carried-forward"
            mappings[t] = {**row, "notes": notes}
            carried += 1

    return {
        "questions": sorted(new_questions.values(), key=lambda r: r["question_key"]),
        "mappings": sorted(mappings.values(), key=lambda r: r["question_key"]),
        "review": sorted(review, key=lambda r: (r["reason"], r["event_title"], r["ticker"])),
        "carried": carried, "shared": sum(m["question_key"] in existing for m in mappings.values()),
    }


def report(cat: Dict, n_events: int) -> None:
    ms = cat["mappings"]
    print(f"Scanned {n_events} open Kalshi election events.")
    print(f"Auto-mapped {len(ms)} markets ({cat['carried']} carried forward): "
          f"{cat['shared']} onto questions Polymarket already covers, "
          f"{len(cat['questions'])} new Kalshi-only questions.")
    by_office = Counter(m["question_key"].split("-")[2] for m in ms)
    print("by office: " + ", ".join(f"{o}={n}" for o, n in sorted(by_office.items())))
    reasons = Counter(r["reason"].split(":")[0] for r in cat["review"])
    print(f"\n{len(cat['review'])} live markets need a human decision -> {REVIEW_OUT.relative_to(SEEDS_DIR.parent)}")
    for reason, n in reasons.most_common():
        print(f"  {n:4}  {reason}")


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Generate Kalshi mappings from strict templates.")
    parser.add_argument("--check", action="store_true", help="report only; write nothing")
    args = parser.parse_args(argv)
    events = kalshi.fetch_election_events()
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
