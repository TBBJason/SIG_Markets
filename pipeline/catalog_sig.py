"""Build the SIG catalog: map SIG exchanges onto OUR questions, by strict templates.

    python -m pipeline.catalog_sig            # fetch live, write the generated seed file
    python -m pipeline.catalog_sig --check    # report only, write nothing

SIG words its markets almost exactly like our canonical questions:

    "Will the Republican Party win the Rhode Island Senate?"   -> 2026-RI-SEN-REP
    "Will the Democratic Party win the NH-01 House race?"      -> 2026-NH-HOUSE-01-DEM
    "Will the Independent Party win the Montana Senate?"       -> 2026-MT-SEN-IND

(our own House title says "House seat"; SIG says "House race" — that's the only
difference, and the templates below allow both.)

Same rule as the other catalogs: a market is auto-mapped only if its title
matches a fully anchored template, the place resolves to a real state code, and
no other exchange produces the same question_key. Everything else goes to
seeds/catalog/sig_review.csv for a human. SIG is the market we TRADE, so a
wrong mapping is worse here than anywhere else: it would compute an edge
against the wrong question and size a real order from it.

Each SIG market in this tournament is binary and carries the party in its own
title, so `yes_means_yes` is always true — there's no side to flip.

Chamber control ("Will the Democratic Party win the U.S. Senate?") is NOT
auto-mapped: "U.S." is not a state, and winning the chamber is a different
claim from winning a seat. Those four contracts are mapped by hand in
seeds/mappings/sig.manual.csv.

IMPORTANT, read once: SIG's resolution rules are NOT checked here (the API
exposes no rules text). The mapping assumes SIG settles "party X wins office Y
in 2026" the same way we mean it. Before trading a contract, read its rules in
the SIG UI. Phase 2 §2 has the known differences between sources.

Files WRITTEN (generated; never hand-edit):
    seeds/questions/sig_catalog.csv      questions only SIG lists
    seeds/mappings/sig.catalog.csv
    seeds/catalog/sig_review.csv
Files READ (hand-written, and they win):
    seeds/catalog/sig_exclude.csv
    seeds/mappings/sig.manual.csv
"""

from __future__ import annotations

import argparse
import re
from collections import Counter, defaultdict
from typing import Dict, List, Tuple, Union

from config import SIG_TOURNAMENT
from pipeline.catalog import (
    MAPPING_COLS,
    QUESTION_COLS,
    build_rows,
    parse_place,
    write_csv,
)
from pipeline.seed import SEEDS_DIR, read_csv

QUESTIONS_OUT = SEEDS_DIR / "questions" / "sig_catalog.csv"
MAPPINGS_OUT = SEEDS_DIR / "mappings" / "sig.catalog.csv"
REVIEW_OUT = SEEDS_DIR / "catalog" / "sig_review.csv"
EXCLUDE_IN = SEEDS_DIR / "catalog" / "sig_exclude.csv"
MANUAL_MAPPINGS_IN = SEEDS_DIR / "mappings" / "sig.manual.csv"
REVIEW_COLS = ["reason", "exchange_id", "market_id", "title", "option"]

# SIG writes "the Independent Party" where we say "an independent".
PARTY = r"(?P<party>Democratic|Republican|Independent)"
OFFICE = r"(?P<office>Senate|Governor|Lieutenant Governor|Attorney General|Secretary of State)"
TITLE_TEMPLATES = (
    # statewide: "Will the Republican Party win the Rhode Island Senate?"
    re.compile(rf"^Will the {PARTY} Party win the (?P<where>.+?) {OFFICE}\?$"),
    # House: "Will the Democratic Party win the NH-01 House race?" (or "seat")
    re.compile(rf"^Will the {PARTY} Party win the (?P<where>[A-Z]{{2}}-(?:\d{{2}}|AL)) "
               r"(?P<office>House) (?:race|seat)\?$"),
)
PARTY_CODE = {"Democratic": "DEM", "Republican": "REP", "Independent": "IND"}


def classify(contract: dict) -> Union[Tuple[str, dict], str]:
    """(question_key, question_row) if auto-mappable, else a reason string."""
    title = (contract.get("title") or "").strip()
    for template in TITLE_TEMPLATES:
        m = template.match(title)
        if m:
            break
    else:
        return "title matches no template (chamber control, named candidate, non-election?)"
    place = parse_place(m.group("where"), m.group("office"))
    if place is None:
        return f"'{m.group('where')}' is not a recognized state or district"
    if (contract.get("option") or "YES").strip().upper() not in ("YES", ""):
        # Party is already in the title, so a multi-outcome option would make
        # the contract's YES ambiguous. Never guess on the market we trade.
        return f"unexpected option label {contract.get('option')!r} on a party-winner title"
    return build_rows(place, m.group("office"), PARTY_CODE[m.group("party")])


def _review(reason: str, c: dict) -> dict:
    return {"reason": reason, "exchange_id": c["external_id"], "market_id": c.get("market_id") or "",
            "title": (c.get("title") or "").strip(), "option": c.get("option") or ""}


def _other_questions() -> Dict[str, dict]:
    out = {}
    for path in sorted((SEEDS_DIR / "questions").glob("*.csv")):
        if path != QUESTIONS_OUT:
            out.update({r["question_key"]: r for r in read_csv(path)})
    return out


def build_catalog(contracts: List[dict]) -> Dict:
    excluded = {r["external_id"] for r in read_csv(EXCLUDE_IN)} if EXCLUDE_IN.exists() else set()
    manual = read_csv(MANUAL_MAPPINGS_IN) if MANUAL_MAPPINGS_IN.exists() else []
    manual_ids = {r["external_id"] for r in manual}
    manual_keys = {r["question_key"] for r in manual}
    existing = _other_questions()

    candidates: Dict[str, List[Tuple[dict, dict]]] = defaultdict(list)
    review: List[dict] = []
    for c in contracts:
        xid = c["external_id"]
        if xid in excluded:
            review.append(_review("excluded by sig_exclude.csv", c))
            continue
        if xid in manual_ids:
            continue
        result = classify(c)
        if isinstance(result, str):
            review.append(_review(result, c))
            continue
        key, q = result
        if key in manual_keys:
            review.append(_review(f"{key} already mapped manually", c))
            continue
        candidates[key].append((q, c))

    new_questions: Dict[str, dict] = {}
    mappings: Dict[str, dict] = {}
    for key, hits in candidates.items():
        if len(hits) > 1:
            for _, c in hits:
                review.append(_review(f"ambiguous: {len(hits)} exchanges produce {key}", c))
            continue
        q, c = hits[0]
        if key not in existing:
            new_questions[key] = q
        mappings[c["external_id"]] = {
            "external_id": c["external_id"], "question_key": key, "yes_means_yes": "true",
            "notes": f"market={c.get('market_id')}; title={(c.get('title') or '').strip()}",
        }

    # Carry forward mappings for exchanges that have dropped out of the open
    # list (settled): their final prices still need a question to attach to.
    seen = {c["external_id"] for c in contracts}
    carried = 0
    if MAPPINGS_OUT.exists():
        old_q = {r["question_key"]: r for r in read_csv(QUESTIONS_OUT)} if QUESTIONS_OUT.exists() else {}
        taken = {m["question_key"] for m in mappings.values()} | manual_keys
        for row in read_csv(MAPPINGS_OUT):
            xid, key = row["external_id"], row["question_key"]
            if xid in seen or xid in mappings or xid in excluded or xid in manual_ids or key in taken:
                continue
            if key not in existing and key not in old_q:
                continue
            if key in old_q and key not in existing:
                new_questions[key] = old_q[key]
            notes = row["notes"] if "carried-forward" in row["notes"] else row["notes"] + "; carried-forward"
            mappings[xid] = {**row, "notes": notes}
            carried += 1

    # Races where SIG lists only one side: fine (each side is its own
    # question), but worth seeing — the race won't sum to 1 on SIG.
    by_race: Dict[str, int] = Counter()
    for m in mappings.values():
        by_race[m["question_key"].rsplit("-", 1)[0]] += 1
    return {
        "questions": sorted(new_questions.values(), key=lambda r: r["question_key"]),
        "mappings": sorted(mappings.values(), key=lambda r: r["question_key"]),
        "review": sorted(review, key=lambda r: (r["reason"], r["title"])),
        "carried": carried,
        "shared": sum(m["question_key"] in existing for m in mappings.values()),
        "one_sided": sorted(r for r, n in by_race.items() if n == 1),
    }


def fetch_contracts(slug: str) -> List[dict]:
    from pipeline.sources import sig

    client = sig.SigClient()
    markets = client.tournament_markets(slug, status="any")
    return sig.contracts(markets, slug)


def report(cat: Dict, n: int) -> None:
    ms = cat["mappings"]
    print(f"Scanned {n} SIG contracts.")
    print(f"Auto-mapped {len(ms)} ({cat['carried']} carried forward): {cat['shared']} onto questions "
          f"we already have, {len(cat['questions'])} new SIG-only questions.")
    by_office = Counter(m["question_key"].split("-")[2] for m in ms)
    print("by office: " + ", ".join(f"{o}={c}" for o, c in sorted(by_office.items())))
    reasons = Counter(r["reason"].split(":")[0] for r in cat["review"])
    print(f"\n{len(cat['review'])} contracts need a human decision -> {REVIEW_OUT.relative_to(SEEDS_DIR.parent)}")
    for reason, c in reasons.most_common():
        print(f"  {c:4}  {reason}")
    if cat["one_sided"]:
        print(f"\n{len(cat['one_sided'])} races where SIG lists only one side "
              f"(normal; the race just won't sum to 1 on SIG):")
        print("  " + ", ".join(cat["one_sided"][:12]) + (" ..." if len(cat["one_sided"]) > 12 else ""))
    print("\nSIG resolution rules are not machine-readable: read a contract's rules in the SIG UI "
          "before trading it.")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Generate SIG mappings from strict title templates.")
    parser.add_argument("--tournament", default=SIG_TOURNAMENT, metavar="SLUG")
    parser.add_argument("--check", action="store_true", help="report only; write nothing")
    args = parser.parse_args(argv)
    if not args.tournament:
        print("No tournament: pass --tournament SLUG or set SIG_TOURNAMENT.")
        return 1

    contracts = fetch_contracts(args.tournament)
    cat = build_catalog(contracts)
    report(cat, len(contracts))
    if args.check:
        print("\n--check: nothing written.")
        return 0
    write_csv(QUESTIONS_OUT, QUESTION_COLS, cat["questions"])
    write_csv(MAPPINGS_OUT, MAPPING_COLS, cat["mappings"])
    write_csv(REVIEW_OUT, REVIEW_COLS, cat["review"])
    print("\nWrote generated seed files. Review the git diff, then run `python -m pipeline.seed`.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
