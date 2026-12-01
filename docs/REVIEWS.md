# Verifying review reports and their subjects

Use `delegate_job` or `delegate_loop` with `action="verify"` after the worker finishes. Supply a `verdict` for the worker deliverable and concrete `evidence` for the decision. When you also validated the subject of the report, supply `subject_verdict` and pass its evidence separately with `subject_evidence`, or use the same evidence for both decisions. Updating the report alone preserves the last explicit subject decision and its evidence.

| Field | Values | What it records |
| --- | --- | --- |
| `verdict`, stored as `review` | `accepted`, `needs-work`, `blocked` | Whether the report satisfies the worker's acceptance criteria. |
| `subject_verdict` | `passed`, `needs-work`, `blocked` | Whether the reviewed artifact passed its checks, needs revision, or could not be evaluated because of a blocker. |

A report that accurately reproduces a defect is an accepted worker deliverable. Record the defect separately on the subject.

```sh
delegate-agent verify JOB --session-id SID --verdict accepted \
  --evidence "Reviewed the report and reproduced its finding." \
  --subject-verdict needs-work --subject-evidence "Fixture round_even returned 3, expected 2."
```

If the report skipped a required check and you have no subject conclusion, use `verdict="needs-work"` with evidence of the omission. Omit `subject_verdict` when you have no new subject judgment. An omitted value preserves any explicit subject judgment already recorded on that job. An evidenced Sol report rejection can qualify for the existing Sol-first escalation policy. A verified defect in the subject is compatible with a successful Sol attempt.

For a subject that needs revision, address the finding and redo the review under the same work item. Two unresolved `needs-work` rounds hit the review cap. A `blocked` subject requires resolving the blocker and verifying again. An accepted report alone leaves prior explicit subject findings open. Reuse after an explicit finding requires a passing subject verdict, report acceptance, and a valid evidence checkpoint. A new checkpoint clears a prior passing verdict on that job and retains unresolved subject findings.

Persistent steps with unresolved subject findings cannot advance or finish as accepted. Use `retry` for a revised subject to retain the cycle and work item. Report collection and goal acceptance remain independent of verification.

Older reviewer records with a single negative verdict can be ambiguous. Legacy `needs-work` rounds still count toward the gate cap. Ambiguous records may contribute measured cost but do not establish a quality failure or authorize a Sol-first escalation. Historical records are left as written. Proven pre-inference failures provide no model quality sample.

## Reviewing a revision

After collecting and verifying a review with outstanding findings, inspect `review_followup` in its verification receipt or job status. For an auto-enabled session, pass its `arguments` to `delegate_run`, adding the revised task, acceptance, rationale and current input paths. The worker starts a fresh read-only review in the same open parent task and source directory. The prior job ID binds the work item. The caller may explicitly pin a permitted reviewer. A short CLI equivalent is:

```sh
delegate-agent ask auto "Recheck the two findings against the revised code" --session-id SID --review-of JOB --files src/revised.py
```

`review_round_number` is the current one-based review round. An infrastructure failure before a finding does not consume a subject-revision round. A new `-r2` work item would be counted as a separate subject. Keep legacy keys as recorded. Persistent loops use the existing same-step retry action. At the cap, the receipt asks the parent to resolve the remaining findings.
