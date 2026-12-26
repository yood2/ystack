from dataclasses import dataclass, replace
from pathlib import Path

PROMPTS = Path(__file__).with_name("prompts")
SCHEMAS = Path(__file__).with_name("schemas")


@dataclass(frozen=True)
class Workflow:
    name: str
    outputs: tuple[str, ...]
    reviewers: tuple[str, ...]
    domain_lens: str
    max_iters: int = 3
    verify_cmd: str | None = None
    producer: bool = True


REFUTER_DECISIONS = {
    "factual_validity": ("CONFIRMED", "REFUTED", "UNRESOLVED"),
    "materiality": ("CONFIRMED", "ADVISORY", "UNRESOLVED", "DUPLICATE"),
}
REFUTERS = tuple(REFUTER_DECISIONS)
CODE = ("correctness", "simplicity")
WORKFLOWS = {
    "research": Workflow("research", ("RESEARCH.md",), ("accuracy", "coverage"), "evidence", 1),
    "plan": Workflow("plan", ("PLAN.md",), ("simplicity", "edge_cases"), "feasibility"),
    "build": Workflow("build", (), CODE, "reproducibility"),
    "review": Workflow("review", (), CODE, "reproducibility", 1, producer=False),
    "write": Workflow("write", ("DRAFT.md",), ("anti_slop_voice", "clarity_structure"), "reader_impact"),
}
MULTIPHASE = replace(WORKFLOWS["plan"], outputs=("SPEC.md", "PHASES.md"))
