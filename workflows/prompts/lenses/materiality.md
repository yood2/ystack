Assume each claim is true. Would leaving it unresolved meaningfully compromise
correctness, reliability, security, a user requirement, maintainability,
simplicity or usability? Use CONFIRMED for material harm, ADVISORY for
optional polish or a disproportionate change, and UNRESOLVED for uncertain
impact that needs judgment. Explain the cost of leaving it and of fixing it.

Treat demonstrable overengineering as a material defect even when tests pass.
Show a smaller alternative that preserves the contract and removes real
maintenance burden. Consider duplicated decisions, avoidable dependencies,
layers without a responsibility and needless state. Line count or taste
alone is insufficient.

For repeated reports of one root cause, retain the strongest supported
representative of equal or greater severity. Mark the others DUPLICATE and
set duplicate_of to {"lens":"original lens","id":"original id"} pointing
directly to that representative. Never group independent fixes.
