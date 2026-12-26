"""Approval policy and prompt boundaries, exercised without model calls."""
import json
import unittest

from tests.support import ProjectTest
from workflows.configs import SCHEMAS
from workflows.decisions import assess, check_refutation, revision
from workflows.runner import report


def finding(n=1, severity="major", proof="demonstrated"):
    return {"lens": "simplicity", "id": str(n), "category": "maintainability",
            "location": f"parser:{n}", "severity": severity, "claim": f"duplicated policy {n}",
            "suggested_fix": "use the existing parser",
            "evidence": {"type": proof, "trigger": "edit", "expected": "one policy",
                         "observed": "two sources of truth", "reproduction": ""}}


def judgment(item, decision, duplicate=None):
    return {"lens": item["lens"], "id": item["id"], "decision": decision, "reason": "checked",
            "evidence": "trace", "duplicate_of": duplicate}


class DecisionTests(unittest.TestCase):
    def test_refuter_decisions_cannot_cross_roles(self):
        first, second = finding(), finding(2)
        duplicate = {"lens": first["lens"], "id": first["id"]}
        for role, forbidden in (("factual_validity", "ADVISORY"), ("factual_validity", "DUPLICATE"),
                                ("materiality", "REFUTED")):
            rows = [judgment(first, "CONFIRMED"),
                    judgment(second, forbidden, duplicate if forbidden == "DUPLICATE" else None)]
            with self.subTest(role=role, decision=forbidden), self.assertRaisesRegex(ValueError, role):
                check_refutation({"decisions": rows, "criteria": []}, role, [first, second], [])

    def test_evidence_is_required(self):
        item = finding()
        del item["lens"]
        proof = item.pop("evidence")

        def parse(candidate):
            report(json.dumps({"lens": "simplicity", "comments": [candidate]}), "simplicity", [], False)

        with self.assertRaises(ValueError):
            parse(item)
        for bad in (None, {}, dict(proof, type="reproduced"), dict(proof, type="guess"),
                    dict(proof, trigger=" "), dict(proof, observed=""), dict(proof, reproduction="cmd")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse(dict(item, evidence=bad))
        parse(dict(item, evidence=dict(proof, type="reproduced", reproduction="run test")))

    def test_exact_accounting_for_every_decision_and_criterion(self):
        c = finding()
        row = judgment(c, "CONFIRMED")
        check = {"id": "C1", "status": "MET", "evidence": "verified"}
        bad = [([], [check]), ([row, row], [check]), ([row], []), ([row], [check, check]),
               ([row], [dict(check, id="other")]), ([row], [dict(check, evidence="")])]
        for update in ({"id": "2"}, {"decision": "REFUTED"}, {"evidence": " "}, {"reason": ""},
                       {"decision": "DUPLICATE"}, {"duplicate_of": {"lens": "simplicity", "id": "1"}}):
            bad.append(([dict(row, **update)], [check]))
        for decisions, criteria in bad:
            with self.subTest(rows=decisions, checks=criteria), self.assertRaises(ValueError):
                check_refutation({"decisions": decisions, "criteria": criteria}, "materiality", [c], ["C1"])

    def test_duplicates_cannot_disappear_into_a_chain_or_weaker_representative(self):
        first, second = finding(1, "blocker"), finding(2)
        a = judgment(first, "DUPLICATE", {"lens": "simplicity", "id": "2"})
        b = judgment(second, "DUPLICATE", {"lens": "simplicity", "id": "1"})
        for rows in ([a, b], [a, judgment(second, "ADVISORY")]):
            with self.assertRaises(ValueError):
                check_refutation({"decisions": rows, "criteria": []}, "materiality", [first, second], [])
        facts = [judgment(first, "REFUTED"), judgment(second, "CONFIRMED")]
        reports = [{"decisions": facts, "criteria": []},
                   {"decisions": [judgment(first, "CONFIRMED"), b], "criteria": []}]
        self.assertEqual(assess([first, second], reports)[0]["verdict"], "ESCALATE")

    def test_refuted_representative_cannot_hide_a_material_minor_duplicate(self):
        fresh = finding(severity="minor")
        prior = dict(fresh, lens="prior", evidence=dict(fresh["evidence"], trigger="other edit"))
        duplicate = judgment(prior, "DUPLICATE", {"lens": fresh["lens"], "id": fresh["id"]})
        impacts = [judgment(fresh, "CONFIRMED"), duplicate]
        for fact in ("CONFIRMED", "UNRESOLVED"):
            with self.subTest(fact=fact):
                facts = [judgment(fresh, "REFUTED"), judgment(prior, fact)]
                reports = [{"decisions": rows, "criteria": []} for rows in (facts, impacts)]
                result, _ = assess([fresh, prior], reports)
                self.assertEqual(result["verdict"], "ESCALATE")
                self.assertEqual(result["comments"], [dict(prior, decision="UNRESOLVED")])

    def test_uncertainty_and_advice(self):
        cases = [
            ("minor", "demonstrated", "CONFIRMED", "ADVISORY", "PASS"),
            ("minor", "demonstrated", "CONFIRMED", "UNRESOLVED", "PASS"),
            ("major", "demonstrated", "REFUTED", "CONFIRMED", "PASS"),
            ("major", "plausible", "UNRESOLVED", "ADVISORY", "ESCALATE"),
            ("major", "demonstrated", "CONFIRMED", "UNRESOLVED", "ESCALATE"),
            ("minor", "speculative", "CONFIRMED", "CONFIRMED", "ESCALATE"),
            ("blocker", "demonstrated", "CONFIRMED", "ADVISORY", "ESCALATE"),
            ("major", "demonstrated", "CONFIRMED", "CONFIRMED", "REVISE"),
        ]
        for severity, proof, fact, impact, verdict in cases:
            item = finding(severity=severity, proof=proof)
            reports = [{"decisions": [judgment(item, d)], "criteria": []} for d in (fact, impact)]
            with self.subTest(case=(fact, impact, severity)):
                self.assertEqual(assess([item], reports)[0]["verdict"], verdict)

    def test_every_blocker_reaches_the_producer(self):
        items = [finding(1)] + [finding(i, "blocker") for i in range(2, 9)]
        reports = [{"decisions": [judgment(c, "CONFIRMED") for c in items], "criteria": []}] * 2
        result, _ = assess(items, reports)
        fixes, pending = revision(result)
        self.assertEqual(len(fixes["comments"]), 7)
        self.assertTrue(all(c["severity"] == "blocker" for c in fixes["comments"]))
        self.assertEqual(len(pending), 8)


class WorkflowTests(ProjectTest):
    def test_reviewer_categories_come_from_the_schema(self):
        schema = json.loads((SCHEMAS / "reviewer.json").read_text(encoding="utf-8"))
        choices = schema["properties"]["comments"]["items"]["properties"]["category"]["enum"]
        result = self.command("review", "--dry-run")
        self.assertEqual(result.returncode, 1, result.stderr)
        for lens in ("correctness", "simplicity"):
            body = (self.latest("review") / f"iter_1/prompts/{lens}.md").read_text()
            self.assertIn(json.dumps(choices), body)
            self.assertNotIn("$categories", body)
            item = finding()
            del item["lens"]
            for category in choices:
                report(json.dumps({"lens": lens, "comments": [dict(item, category=category)]}), lens, [], False)
            with self.assertRaisesRegex(ValueError, "category"):
                report(json.dumps({"lens": lens, "comments": [dict(item, category="other")]}), lens, [], False)

    def test_one_material_design_defect_blocks_green_build(self):
        self.agent('''
if role == "producer":
    print("made changes")
elif refuting:
    other = "materiality" if role == "factual_validity" else "factual_validity"
    (Path.home() / role).touch()
    for _ in range(200):
        if (Path.home() / other).exists():
            break
        time.sleep(.01)
    else:
        sys.exit("refuters did not overlap")
    assert "trace " + other not in body
    print(json.dumps(answer(lesson="observation " + role)))
else:
    assert "## Candidate findings" not in body
    items = [issue(claim="two policy engines", category="simplicity")] if role == "simplicity" else []
    print(json.dumps(answer(items)))
''')
        result = self.command("build", "edit", "--verify", "exit 0", "--max-iters", "4")
        self.assertEqual(result.returncode, 1, result.stderr)
        root = self.latest("build")
        self.assertIn("two policy engines", (root / "iter_2/prompts/producer.md").read_text())
        self.assertFalse((root / "iter_3").exists())
        self.assertIn("No progress", result.stdout)
        meta = json.loads((root / "run_meta.json").read_text())
        self.assertEqual((meta["verdict"], meta["verify_exit"]), ("ESCALATE", 0))
        self.assertIn("observation materiality", (root.parent / "lessons.md").read_text())

    def test_criteria_are_frozen_checked_even_without_comments_and_can_force_revision(self):
        self.agent('''
assert "keep the API" in body
assert (step.parent / "criteria.json").is_file()
if role == "producer":
    if step.name == "iter_2":
        assert "missing migration step" in body and "old plan" in body
        print("new plan")
    else:
        print("old plan")
else:
    response = answer()
    if role == "factual_validity" and step.name == "iter_1":
        response["criteria"][-1].update(status="UNMET", evidence="missing migration step")
    print(json.dumps(response))
''')
        result = self.command("plan", "design", "--criterion", "keep the API")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.root / "PLAN.md").read_text(), "new plan\n")
        run = self.latest("plan")
        self.assertEqual(json.loads((run / "criteria.json").read_text())["C3"], "keep the API")
        self.assertEqual(json.loads((run / "iter_1/accepted.json").read_text())["verdict"], "REVISE")

    def test_uncertain_criterion_stops_publication(self):
        self.agent('''
if role == "producer":
    print("report")
else:
    data = answer()
    if role == "materiality":
        data["criteria"][-1].update(status="UNRESOLVED", evidence="missing customer decision")
    print(json.dumps(data))
''')
        result = self.command("research", "investigate", "--criterion", "cover users")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("cover users", result.stdout)
        self.assertIn("missing customer decision", result.stdout)
        self.assertFalse((self.root / "RESEARCH.md").exists())

    def test_advisory_display_limit_and_individual_refutations(self):
        self.agent('''
items = [issue(str(i), "note-" + str(i), "minor") for i in range(9)] if role == "simplicity" else []
data = answer(items, decision="ADVISORY" if role == "materiality" else "CONFIRMED")
if role == "factual_validity":
    data["decisions"][-1].update(decision="REFUTED", evidence="the caller guards it")
print(json.dumps(data))
''')
        result = self.command("review")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.count("note-"), 5)
        step = self.latest("review") / "iter_1"
        self.assertEqual(len(json.loads((step / "accepted.json").read_text())["comments"]), 8)
        audit = json.loads((step / "refuter.json").read_text())["decisions"]
        self.assertEqual(len(audit), 9)
        self.assertEqual(audit[-1]["decision"], "REFUTED")
        self.assertEqual(audit[-1]["factual_validity"]["evidence"], "the caller guards it")

    def test_prior_defect_cannot_vanish_when_reviewers_miss_it(self):
        self.agent('''
if role == "producer":
    print("same plan")
elif refuting:
    data = answer()
    if step.name == "iter_2":
        assert len(data["decisions"]) == 1 and data["decisions"][0]["lens"] == "prior"
    print(json.dumps(data))
else:
    assert "persistent defect" not in body
    items = [issue(claim="persistent defect")] if role == "simplicity" and step.name == "iter_1" else []
    print(json.dumps(answer(items)))
''')
        result = self.command("plan", "design")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("No progress", result.stdout)
        step = self.latest("plan") / "iter_2"
        claim, = json.loads((step / "merged.json").read_text())
        self.assertEqual(claim["origin"], {"lens": "simplicity", "id": "1"})
        self.assertNotIn("decision", claim)
        self.assertFalse((self.root / "PLAN.md").exists())

    def test_refuting_a_new_trigger_does_not_clear_the_old_one(self):
        self.agent(r'''
if role == "producer":
    print("edited parser")
elif refuting:
    data = answer()
    if step.name == "iter_2" and role == "factual_validity":
        for row in data["decisions"]:
            if row["lens"] == "correctness":
                row.update(decision="REFUTED", evidence="rejects February 29, 2023")
    print(json.dumps(data))
else:
    assert "April 31" not in body
    item = issue(claim="accepts invalid dates")
    date = "April 31" if step.name == "iter_1" else "February 29, 2023"
    item["evidence"].update(type="reproduced", trigger=date, observed="accepted " + date,
                            reproduction="check " + date)
    print(json.dumps(answer([item] if role == "correctness" else [])))
''')
        result = self.command("build", "edit")
        self.assertEqual(result.returncode, 1, result.stderr)
        run = self.latest("build")
        first, = json.loads((run / "iter_1/merged.json").read_text())
        step = run / "iter_2"
        for lens in ("factual_validity", "materiality"):
            body = (step / f"prompts/{lens}.md").read_text()
            fresh, prior = json.loads(body.split("## Candidate findings\n")[-1])
            self.assertEqual(fresh["evidence"]["trigger"], "February 29, 2023")
            self.assertEqual(prior["lens"], "prior")
            self.assertEqual(prior["evidence"], first["evidence"])
            self.assertNotIn("decision", prior)
        survivor, = json.loads((step / "accepted.json").read_text())["comments"]
        self.assertEqual(survivor["decision"], "CONFIRMED")
        self.assertEqual(survivor["evidence"], first["evidence"])

    def test_grouped_triggers_are_rechecked_after_a_partial_fix(self):
        self.agent(r'''
if role == "producer":
    if step.name == "iter_3":
        assert "June 31" in body and "April 31" not in body
    print("edited parser")
elif refuting:
    data = answer()
    if role == "materiality" and step.name == "iter_2":
        data["decisions"][1].update(decision="DUPLICATE", duplicate_of=dict(lens="correctness", id="1"))
    if role == "factual_validity" and step.name == "iter_3":
        data["decisions"][0].update(decision="REFUTED", evidence="June 31 rejected")
    print(json.dumps(data))
else:
    assert "April 31" not in body and "June 31" not in body
    items = []
    if role == "correctness" and step.name != "iter_3":
        date = "April 31" if step.name == "iter_1" else "June 31"
        item = issue(claim="accepts invalid dates")
        item["evidence"].update(type="reproduced", trigger=date, observed="accepted " + date,
                                reproduction="check " + date)
        items.append(item)
    print(json.dumps(answer(items)))
''')
        result = self.command("build", "edit")
        self.assertEqual(result.returncode, 1, result.stderr)
        run = self.latest("build")
        second = run / "iter_2"
        grouped = json.loads((second / "merged.json").read_text())
        review = json.loads((second / "accepted.json").read_text())
        representative, = review["comments"]
        self.assertEqual(representative["evidence"]["trigger"], "June 31")
        duplicate, = review["confirmed_duplicates"]
        self.assertEqual(duplicate["evidence"], grouped[1]["evidence"])
        last = run / "iter_3"
        for lens in ("factual_validity", "materiality"):
            body = (last / f"prompts/{lens}.md").read_text()
            claims = json.loads(body.split("## Candidate findings\n")[-1])
            self.assertEqual([(c["lens"], c["id"]) for c in claims], [("prior", "1"), ("prior", "2")])
            self.assertEqual([c["evidence"] for c in claims], [c["evidence"] for c in grouped])
            self.assertTrue(all("decision" not in c for c in claims))
        report = json.loads((last / "accepted.json").read_text())
        self.assertEqual(report["verdict"], "ESCALATE")
        remaining, = report["comments"]
        self.assertEqual(remaining["evidence"]["trigger"], "April 31")
        self.assertEqual(remaining["decision"], "CONFIRMED")

    def test_clearing_one_of_two_distinct_findings_counts_as_progress(self):
        for field, first, second in (("trigger", "April 31", "June 31"),
                                     ("expected", "inventory released", "funds released"),
                                     ("observed", "inventory held", "funds held"),
                                     ("reproduction", "importer csv", "importer json")):
            with self.subTest(field=field):
                self.agent(f'''
if role == "producer":
    print("edited checkout")
else:
    items = []
    if role == "correctness" and step.name == "iter_1":
        for value in ({first!r}, {second!r}):
            item = issue(value)
            if {field!r} == "reproduction":
                item["evidence"]["type"] = "reproduced"
            item["evidence"][{field!r}] = value
            items.append(item)
    data = answer(items)
    if role == "factual_validity" and step.name != "iter_1":
        data["decisions"][0]["decision"] = "REFUTED"
    print(json.dumps(data))
''')
                result = self.command("build", "edit")
                self.assertEqual(result.returncode, 0, result.stderr)
                run = self.latest("build")
                remaining, = json.loads((run / "iter_3/merged.json").read_text())
                self.assertEqual(remaining["evidence"][field], second)

    def test_minor_uncertainty_returns_only_to_refuters(self):
        self.agent('''
if role == "producer":
    if step.name == "iter_2":
        assert "confirmed fix" in body and "uncertain risk" not in body
    print("draft")
elif refuting:
    data = answer()
    if step.name == "iter_1":
        data["decisions"][1]["decision"] = "UNRESOLVED"
    else:
        assert "confirmed fix" in body and "uncertain risk" in body
        assert len(data["decisions"]) == 2
        if role == "factual_validity":
            for row in data["decisions"]:
                row["decision"] = "REFUTED"
    print(json.dumps(data))
else:
    assert "uncertain risk" not in body and "confirmed fix" not in body
    items = [issue("1", "confirmed fix"), issue("2", "uncertain risk", "minor")]
    print(json.dumps(answer(items if step.name == "iter_1" and role == "anti_slop_voice" else [])))
''')
        result = self.command("write", "post")
        self.assertEqual(result.returncode, 0, result.stderr)
        merged = json.loads((self.latest("write") / "iter_2/merged.json").read_text())
        self.assertEqual([(c["lens"], c["id"]) for c in merged], [("prior", "1"), ("prior", "2")])

    def test_approved_document_surfaces_advice(self):
        self.agent('''
if role == "producer":
    print("draft")
else:
    items = [issue(claim="optional change", severity="minor")] if role == "anti_slop_voice" else []
    print(json.dumps(answer(items, decision="ADVISORY" if role == "materiality" else "CONFIRMED")))
''')
        result = self.command("write", "post")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("optional change", result.stdout)
        self.assertIn("PASS", result.stdout)

    def test_deferred_findings_are_rechecked_before_approval(self):
        self.agent('''
if role == "producer":
    if step.name == "iter_2":
        assert "fix-4" in body and "fix-5" not in body
    print("draft")
else:
    items = []
    if role == "anti_slop_voice" and step.name == "iter_1":
        items = [issue(str(i), "fix-" + str(i)) for i in range(6)]
    data = answer(items)
    if role == "factual_validity" and step.name == "iter_2":
        assert len(data["decisions"]) == 6
        for row in data["decisions"][:5]:
            row.update(decision="REFUTED", evidence="fixed in the latest draft")
    print(json.dumps(data))
''')
        result = self.command("write", "post", "--max-iters", "2")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse((self.root / "DRAFT.md").exists())
        self.assertIn("Iteration limit", result.stdout)
        self.assertIn("fix-5", result.stdout)
        self.assertIn("ESCALATE", result.stdout)
