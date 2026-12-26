"""Validate agent judgments and apply the same approval rules to every reviewed workflow."""

import json

from .configs import REFUTER_DECISIONS, REFUTERS, SCHEMAS

SEVERITY = ("blocker", "major", "minor")
_reviewer = json.loads((SCHEMAS / "reviewer.json").read_text(encoding="utf-8"))
CATEGORIES = tuple(_reviewer["properties"]["comments"]["items"]["properties"]["category"]["enum"])
LIMIT = 5


def key(item):
    return item["lens"], item["id"]


def fields(row, *strings, extra=()):
    if (not isinstance(row, dict) or row.keys() != set(strings).union(extra)
            or not all(isinstance(row[k], str) and row[k].strip() for k in strings)):
        raise ValueError(f"expected fields {', '.join((*strings, *extra))} with nonempty text")


def check_findings(comments, lens):
    seen = set()
    for item in comments:
        fields(item, "id", "category", "severity", "location", "claim", "suggested_fix", extra=("evidence",))
        if item["severity"] not in SEVERITY or item["category"] not in CATEGORIES or item["id"] in seen:
            raise ValueError("bad severity, category or duplicate finding ID")
        seen.add(item["id"])
        proof = item["evidence"]
        fields(proof, "type", "trigger", "expected", "observed", extra=("reproduction",))
        if proof["type"] not in ("reproduced", "demonstrated", "plausible", "speculative"):
            raise ValueError("unknown evidence type")
        command = proof["reproduction"]
        if not isinstance(command, str) or bool(command.strip()) != (proof["type"] == "reproduced"):
            raise ValueError("provide a reproduction only and always for an executed check")
    return [dict(c, lens=lens) for c in comments]


def check_refutation(data, role, merged, criteria):
    remaining = set(criteria)
    for check in data["criteria"]:
        fields(check, "id", "status", "evidence")
        if check["id"] not in remaining or check["status"] not in ("MET", "UNMET", "UNRESOLVED"):
            raise ValueError("unknown or repeated criterion or invalid status")
        remaining.remove(check["id"])
    if remaining:
        raise ValueError("check every mandatory criterion")

    allowed = REFUTER_DECISIONS[role]
    candidates = {key(c): c for c in merged}
    decisions = {}
    for row in data["decisions"]:
        fields(row, "lens", "id", "decision", "reason", "evidence", extra=("duplicate_of",))
        ref = key(row)
        if row["decision"] not in allowed:
            raise ValueError(f"{role} decisions must be one of {', '.join(allowed)}")
        if ref not in candidates or ref in decisions:
            raise ValueError("unknown or repeated finding")
        if row["decision"] == "DUPLICATE":
            fields(row["duplicate_of"], "lens", "id")
        elif row["duplicate_of"] is not None:
            raise ValueError("only duplicates can reference another finding")
        decisions[ref] = row
    if decisions.keys() != candidates.keys():
        raise ValueError("decide every candidate exactly once")
    for ref, row in decisions.items():
        if row["duplicate_of"]:
            target = key(row["duplicate_of"])
            if (target not in decisions or decisions[target]["duplicate_of"] or
                    SEVERITY.index(candidates[target]["severity"]) > SEVERITY.index(candidates[ref]["severity"])):
                raise ValueError("reference a direct representative of equal or higher severity")


def disposition(item, fact, impact):
    if fact == "REFUTED":
        return fact
    if fact == "UNRESOLVED" or impact == "UNRESOLVED":
        return "UNRESOLVED"
    if item["evidence"]["type"] in ("plausible", "speculative"):
        return "UNRESOLVED"
    if impact == "ADVISORY" and item["severity"] == "blocker":
        return "UNRESOLVED"
    return impact


def assess(merged, reports):
    """Each refuter has a different question. Neither votes on approval."""
    facts, impacts = ({key(r): r for r in report["decisions"]} for report in reports)
    decisions = {key(c): disposition(c, facts[key(c)]["decision"], impacts[key(c)]["decision"])
                 for c in merged}
    findings = {key(c): c for c in merged}
    audit, comments, confirmed_duplicates = [], [], []
    high_risk = False
    for ref, impact in impacts.items():
        item = findings[ref]
        result = decisions[ref]
        target = key(impact["duplicate_of"]) if impact["duplicate_of"] else ref
        material = impacts[target]["decision"] == "CONFIRMED"
        if result == "DUPLICATE":
            if decisions[target] not in ("CONFIRMED", "ADVISORY"):
                # Losing the representative doesn't clear the group's material impact.
                result = "UNRESOLVED"
            elif material:
                confirmed_duplicates.append(dict(item, decision=result))
        audit.append({"lens": ref[0], "id": ref[1], "decision": result,
                      "factual_validity": facts[ref], "materiality": impact})
        if result in ("REFUTED", "DUPLICATE"):
            continue
        if result == "UNRESOLVED" and (item["severity"] != "minor" or material):
            high_risk = True
        comments.append(dict(item, decision=result))
    comments.sort(key=lambda c: SEVERITY.index(c["severity"]))

    checks = [dict(check, lens=role) for role, report in zip(REFUTERS, reports) for check in report["criteria"]]
    if high_risk or any(c["status"] == "UNRESOLVED" for c in checks):
        verdict, reason = "ESCALATE", "High-risk finding or mandatory criterion needs human judgment."
    elif any(c["status"] == "UNMET" for c in checks) or any(c["decision"] == "CONFIRMED" for c in comments):
        verdict, reason = "REVISE", "A mandatory criterion failed or a material defect was confirmed."
    else:
        verdict, reason = "PASS", "All mandatory criteria met and no confirmed material defects remain."
    decision = {"verdict": verdict, "reason": reason, "comments": comments, "criteria": checks}
    if confirmed_duplicates:
        decision["confirmed_duplicates"] = confirmed_duplicates
    return decision, audit


def open_claims(decision):
    """Each confirmed trigger still needs its own factual check after a grouped fix."""
    pending = [c for c in decision["comments"] if c["decision"] in ("CONFIRMED", "UNRESOLVED")]
    return pending + decision.get("confirmed_duplicates", [])


def revision(decision):
    """Limit producer feedback while retaining all open claims for refutation."""
    pending = open_claims(decision)
    issues = [c for c in pending if c["decision"] == "CONFIRMED"]
    count = max(LIMIT, sum(c["severity"] == "blocker" for c in issues))
    failed = [c for c in decision["criteria"] if c["status"] == "UNMET"]
    return {"comments": issues[:count], "unmet": failed}, pending


def carry_forward(merged, previous):
    """Keep open claims visible to refuters without leaking prior judgments."""
    for i, item in enumerate(previous, 1):
        claim = item.copy()
        del claim["decision"]
        claim.setdefault("origin", {"lens": item["lens"], "id": item["id"]})
        merged.append(dict(claim, lens="prior", id=str(i)))


def outstanding(decision):
    """Compare actual problems, independent of lens IDs, order and advisory noise."""
    return ({(c["category"], c["location"], c["claim"], frozenset(c["evidence"].items()))
             for c in open_claims(decision) if c["decision"] != "UNRESOLVED"},
            {(c["id"], c["evidence"]) for c in decision["criteria"] if c["status"] == "UNMET"})
