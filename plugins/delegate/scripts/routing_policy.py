"""Reasoned per-subtask signals and explicit model-family preferences, without classifier inference."""
from typing import Any
import re
import quota_preference

LEVELS = {"trivial": 0, "simple": 1, "standard": 2, "complex": 3}
KINDS = {"lookup", "documentation", "mechanical", "implementation", "review", "debugging", "architecture", "research"}
SCOPES = {"bounded", "cross-module", "system"}
RATINGS = {"low", "medium", "high"}
VALIDATIONS = {"inspection", "tests", "replay"}
MAX_AUTO_EFFORT = "xhigh"
SELECTION_POLICY = {"cost_band_percent": 15, "low_headroom_percent": 20, "healthy_headroom_percent": 40,
  "order": "capability/permissions/reserve, expected-work band, known quota pressure, tier/family preference, reset/headroom"}
PREFERENCES = {
  "simple": [
    ["terra", "deepseek-flash"],
    ["luna", "haiku", "gemini-flash"],
    ["sol", "sonnet", "gemini-pro"],
    ["astra", "opus", "fable", "gemini-neon", "deepseek-pro"],
  ],
  "standard": [
    ["sol"],
    ["deepseek-flash", "sonnet", "gemini-pro"],
    ["astra", "opus", "fable", "gemini-neon", "deepseek-pro"],
  ],
  "complex": [
    ["astra"],
    ["opus", "fable", "gemini-neon"],
    ["deepseek-flash"],
    ["deepseek-pro"],
  ],
}
PROVIDER_PREFERENCES: dict[str, dict[str, Any]] = {
  "claude": {
    "strengths": ["orchestration", "frontend", "visual-design", "synthesis"],
    "preferred_workflows": ["frontend"],
  },
  "codex": {
    "strengths": ["backend-module", "algorithms", "debugging", "gate-review", "browser-research"],
    "preferred_workflows": ["backend-module", "gate-review", "browser-research"],
  },
  "antigravity": {
    "strengths": ["dual-plan", "copy-ux", "brainstorming", "human-readable-copy"],
    "preferred_workflows": ["dual-plan", "copy-ux"],
    "families": ["gemini-neon", "gemini-pro", "gemini-flash"],
  },
  "deepseek": {
    "strengths": ["bulk-cheap", "documentation", "mechanical", "bounded-exploration"],
    "preferred_workflows": ["bulk-cheap"],
    "default_model": "deepseek-flash",
  },
}


def family(model: str) -> str:
  """Identify routing families without substituting a requested model identifier.

  Args:
    model: Model identifier string.

  Returns:
    Canonical routing family label.
  """
  name = model.lower()
  if "deepseek" in name:
    return "deepseek-flash" if "flash" in name else "deepseek-pro" if "pro" in name else "other"
  if "gemini" in name:
    if "flash" in name or "hydrogen" in name or "helium" in name:
      return "gemini-flash"
    if "neon" in name or "orchestrator" in name:
      return "gemini-neon"
    return "gemini-pro"
  for known in ("terra", "astra", "sol", "luna", "haiku", "sonnet", "opus", "fable"):
    if known in name:
      return known
  return "other"


CLAUDE_CURRENT = {"opus": "claude-opus-5-6", "sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}
CODEX_FLOORS = {"astra": (6, 3), "sol": (6, 2), "terra": (6, 1), "luna": (6, 0)}


def automatic_models(names: list[str], kind: str) -> set[str]:
  """Keep the latest known generation per family before allowlists, cooldowns or quota scoring."""
  if kind == "antigravity":
    return {name for name in names if re.fullmatch(r"gemini-4-neon-(low|medium|high|xhigh)", name)}
  versions = {}
  floors = dict(CODEX_FLOORS)
  for name in names:
    codex = re.fullmatch(r"gpt-(\d+)(?:\.(\d+))?-(astra|sol|terra|luna)", name)
    claude = re.fullmatch(r"claude-(sonnet|opus|haiku)-(\d+)(?:-(\d+))?", name)
    if codex:
      key, version = codex[3], (int(codex[1]), int(codex[2] or 0))
    elif claude:
      key, version = claude[1], (int(claude[2]), int(claude[3] or 0))
      floors.setdefault(key, tuple(map(int, CLAUDE_CURRENT[key].split("-")[-2:])))
    else:
      continue
    versions[name] = (key, version)
    floors[key] = max(floors[key], version)
  selected = {name for name, (key, version) in versions.items() if version == floors[key]}
  if kind == "anthropic" and "deepseek-flash" in names:
    selected.add("deepseek-flash")
  return selected


def preference(model: str, complexity: str) -> int:
  """Rank user workflow preferences within eligible capability tiers, not benchmarked speed."""
  groups = PREFERENCES.get(complexity, PREFERENCES["simple"])
  return next((i for i, group in enumerate(groups) if family(model) in group), len(groups))


def rank_key(candidate: dict[str, Any], desired_tier: int) -> tuple:
  """Compute deterministic selection ordering within the expected-work band.

  Args:
    candidate: Candidate route dictionary produced during planning.
    desired_tier: Target minimum capability tier (0=fast, 1=workhorse, 2=frontier).

  Returns:
    Tuple key ordered from lowest tier overshoot to expected token volume.
  """
  quota = candidate["quota"]
  tier = candidate["capability_tier"]
  remaining = quota.get("remaining_percent")
  return (
    abs((tier if tier is not None else desired_tier) - desired_tier),
    candidate.get("workflow_rank", 0),
    candidate.get("preference_rank", 0),
    candidate.get("generation_rank", 0),
    not candidate.get("provider_default", False),
    candidate.get("default_model_rank", 1),
    -quota.get("surplus_priority", 0),
    -(remaining if remaining is not None else -1),
    candidate["expected_processed_tokens"],
  )


def lightweight_read(profile: dict[str, Any] | None, workflow: str, sensitive: bool) -> bool:
  """Qualify bounded text inspection for the cross-provider pilot."""
  if sensitive or workflow not in {"auto", "copy-ux", "bulk-cheap", "gate-review"}:
    return False
  if profile is None:
    return workflow == "copy-ux"
  return (profile["kind"] in {"documentation", "lookup", "review"} and profile["scope"] == "bounded"
          and profile["risk"] == "low" and profile["uncertainty"] != "high"
          and profile["validation"] == "inspection" and not profile.get("requires_shell")
          and profile.get("reasoning") != "high")


def select(candidates: list[dict[str, Any]], desired_tier: int, *, read_pilot: bool = False,
           objective: str = "parent-work", trial_bucket: int | None = None, trial_percent: int = 0,
           preference_settings: dict | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
  """Choose among eligible routes without letting family preference hide cost or quota alternatives."""
  band = 1 + SELECTION_POLICY["cost_band_percent"] / 100
  pool = candidates
  parent_ceiling = None
  if objective == "parent-work" and all(c.get("expected_parent_tokens") is not None for c in candidates):
    parent_ceiling = min(c["expected_parent_tokens"] for c in candidates) * band
    pool = [c for c in candidates if c["expected_parent_tokens"] <= parent_ceiling]
  within_parent_tokens = len(pool)
  calls_ceiling = None
  if parent_ceiling is not None and all(c.get("expected_parent_calls") is not None for c in pool):
    calls_ceiling = min(c["expected_parent_calls"] for c in pool) * band
    pool = [c for c in pool if c["expected_parent_calls"] <= calls_ceiling]
  best = min(c["expected_processed_tokens"] for c in pool)
  ceiling = best * band
  close = [c for c in pool if c["expected_processed_tokens"] <= ceiling]
  healthy = any(c["quota"].get("remaining_percent") is not None
    and c["quota"]["remaining_percent"] >= SELECTION_POLICY["healthy_headroom_percent"] for c in close)
  deferred = []
  if healthy:
    deferred = [c for c in close if c["quota"].get("remaining_percent") is not None
      and c["quota"]["remaining_percent"] <= SELECTION_POLICY["low_headroom_percent"]]
    close = [c for c in close if c not in deferred]
  # Keep inline decisions and quality floors intact. Prefer measured subscription headroom
  # over a metered API only among cost-comparable workers at the same capability tier.
  def ranks(c: dict[str, Any]) -> tuple:
    key = rank_key(c, desired_tier)
    surplus = (c.get("funding") == "subscription" and
               (c["quota"].get("remaining_percent") or 0) >= SELECTION_POLICY["healthy_headroom_percent"])
    return (key[0], int(read_pilot and not has_inline and not surplus), *key[1:])
  has_inline = any(c["action"] == "main" for c in close)
  chosen = min(close, key=ranks)
  experiment = {}
  settings = preference_settings or {"mode":"balanced"}
  if (settings["mode"] in {"balanced","shadow"} and read_pilot and trial_bucket is not None
      and trial_percent and chosen["action"] == "delegate"):
    # Both arms require the very same feasible choice; preserve inline, quota and work ceilings.
    challengers = [c for c in close if c["action"] == "delegate"
      and c.get("model_family") in {"terra", "deepseek-flash"}
      and c.get("model_family") != chosen.get("model_family")
      and c["capability_tier"] <= chosen["capability_tier"]
      and c.get("permissions") == chosen.get("permissions") == "read-only"]
    if challengers:
      fast = min(challengers, key=ranks)
      arm = "fast" if trial_bucket < trial_percent else "control"
      def route(row: dict[str, Any]) -> dict[str, Any]:
        return {k: row[k] for k in ("agent", "provider", "model", "effort")}
      experiment = {"name": "bounded-fast-v1", "arm": arm, "percent": trial_percent,
                    "baseline": route(chosen), "challenger": route(fast)}
      if arm == "fast":
        chosen = fast
  chosen, preference_note = quota_preference.prefer(close, chosen, settings, ranks)
  # Keep the nearest alternative from another backend when one is eligible.
  # The same ceiling and quota decision must apply to the explanation as to the winner.
  alternatives = [c for c in candidates if c is not chosen]
  others = [c for c in alternatives if c.get("provider", "main") != chosen.get("provider", "main")]
  alternative = min(others or alternatives, default=None, key=lambda c: (
    c not in pool, c["expected_processed_tokens"] > ceiling, c in deferred,
    max(0, c["expected_processed_tokens"] - ceiling), ranks(c)))
  reason = "only eligible route"
  alternate = None
  if alternative is not None:
    alternate = {k: alternative.get(k) for k in
                 ("action", "agent", "provider", "model", "effort", "expected_processed_tokens", "estimate_source", "funding",
                  "expected_parent_tokens", "parent_estimate_source", "expected_parent_calls")}
    alternate["remaining_percent"] = alternative["quota"].get("remaining_percent")
    if parent_ceiling is not None and alternative["expected_parent_tokens"] > parent_ceiling:
      reason = "less expected parent work through acceptance"
    elif alternative not in pool:
      reason = "fewer expected parent calls to obtain a complete deliverable"
    elif alternative["expected_processed_tokens"] > ceiling:
      reason = "alternative exceeds the expected-work band"
    elif alternative in deferred:
      reason = "alternative has low measured quota headroom"
    else:
      criteria = ("capability tier", "measured subscription headroom for bounded review", "workflow preference", "model-family preference", "model generation", "provider default",
                  "default model", "quota reset", "quota headroom", "expected work")
      reason = next((criterion for criterion, first, second in
                     zip(criteria, ranks(chosen), ranks(alternative))
                     if first != second), "equally ranked; configured order")
  if preference_note["applied"]:
    reason = "quota preference " + settings["mode"] + " " + settings.get("pool", chosen["provider"])
  return chosen, {**SELECTION_POLICY, "objective": objective, "quota_preference": preference_note,
    "order": ("eligible routes, expected parent work band, " + SELECTION_POLICY["order"]
              if parent_ceiling is not None else SELECTION_POLICY["order"]),
    "within_parent_band": within_parent_tokens if parent_ceiling is not None else None,
    "parent_call_ceiling": round(calls_ceiling, 2) if calls_ceiling is not None else None,
    "parent_token_ceiling": round(parent_ceiling) if parent_ceiling is not None else None,
    "eligible_candidates": len(candidates), "within_cost_band": len(close) + len(deferred),
    **({"experiment": experiment} if experiment else {}),
    "alternative": alternate, "deciding_factor": ("bounded fast-route trial within eligible work and quota bands"
      if experiment.get("arm") == "fast" else reason),
    "deferred_low_headroom": sorted({c.get("provider", "main") for c in deferred}),
    "minimum_expected_tokens": best, "expected_token_ceiling": round(ceiling),
    "quota_units": "remaining percentages are headroom signals, not comparable paid credits or token prices"}


def orchestration(profile: dict[str, Any] | None) -> dict[str, Any]:
  """Give the parent a bounded workflow recommendation without starting additional agents."""
  uncertain = bool(profile and (profile["uncertainty"] == "high" or profile["kind"] == "architecture"))
  risky = bool(profile and profile["risk"] == "high")
  return {"pattern": "resolve-then-execute" if uncertain else "bounded-owner",
    "first_step": "Resolve the unknowns and freeze interfaces/acceptance before assigning implementation"
      if uncertain else "Give one owner a complete bounded unit with inputs, outputs and acceptance",
    "review": "Independent targeted review of the risky change plus deterministic validation" if risky else
      "Parent checks artifacts and deterministic evidence; add a reviewer only for unresolved uncertainty",
    "parallelism": "Only independent ready tasks with disjoint writes; use configured concurrency limits",
    "handoff": "Pass decisions, exact input/artifact paths and unresolved questions, not the full transcript",
    "continuation": "Resume the existing owner for local corrections; replan missing inputs or infrastructure failures before model escalation",
    "waiting": "Use the managed waiter; no model polling or duplicate implementation in the parent",
    "execution": "Parent-applied guidance; this recommendation does not launch a workflow or alter permissions"}


def normalize(profile: dict[str, Any] | None) -> dict[str, Any] | None:
  """Validate the parent's own task assessment; profiles cannot enable accounts or tools."""
  if profile is None:
    return None
  choices = {"kind": KINDS, "scope": SCOPES, "uncertainty": RATINGS, "risk": RATINGS, "validation": VALIDATIONS}
  allowed_extra = {"requires_shell", "reason", "reasoning"}
  if not isinstance(profile, dict) or set(profile) - set(choices) - allowed_extra:
    raise ValueError(
      "task_profile accepts kind/scope/uncertainty/risk/validation, optional reasoning/requires_shell/reason"
    )
  for key, allowed in choices.items():
    if not isinstance(profile.get(key), str) or profile[key] not in allowed:
      raise ValueError("task_profile." + key + " must be one of: " + ", ".join(sorted(allowed)))
  if "reasoning" in profile and profile["reasoning"] is not None:
    if not isinstance(profile["reasoning"], str) or profile["reasoning"] not in RATINGS:
      raise ValueError("task_profile.reasoning must be one of: low, medium, high")
  if type(profile.get("requires_shell", False)) is not bool:
    raise ValueError("task_profile.requires_shell must be boolean")
  reason = profile.get("reason", "")
  if not isinstance(reason, str) or len(reason) > 600:
    raise ValueError("task_profile.reason must be text up to 600 characters")
  normalized = {**profile, "requires_shell": profile.get("requires_shell", False), "reason": reason}
  if normalized.get("reasoning") is None:
    normalized.pop("reasoning", None)
  return normalized


def assess(
  profile: dict[str, Any] | None,
  requested: str = "",
  fallback: str = "standard",
  *,
  review_gate: bool = False,
  sensitive_scope: bool = False,
) -> dict[str, Any]:
  """Resolve a per-item floor and recommended effort from explicit semantic factors.

  Args:
    profile: Optional normalized subtask assessment dictionary.
    requested: Optional explicit minimum complexity label.
    fallback: Inherited complexity when ``profile`` and ``requested`` are omitted.
    review_gate: Whether pre-merge 2-tier gate review was requested.
    sensitive_scope: Whether target files/task touch auth, money, external msg, or prod config.

  Returns:
    Assessment dictionary with resolved ``complexity``, ``recommended_effort``, and ``signals``.

  Raises:
    ValueError: If ``profile``, ``requested``, or boolean flags are invalid.
  """
  if type(review_gate) is not bool or type(sensitive_scope) is not bool:
    raise ValueError("review_gate and sensitive_scope must be booleans")
  profile = normalize(profile)
  if requested == "auto":
    requested = ""
  if requested and requested not in LEVELS:
    raise ValueError("complexity must be auto/trivial/simple/standard/complex")
  if profile is None:
    chosen = requested or fallback
    signals = ["No structured assessment; retain the declared/inherited difficulty"]
    if not requested and chosen == "complex":
      signals.append(
        "Inherited parent complexity=complex because task_profile was omitted; "
        "supply per-subtask task_profile to avoid frontier over-provisioning"
      )
    if review_gate and LEVELS[chosen] < LEVELS["standard"]:
      chosen = "standard"
      signals.append("Raised gate-review floor to standard workhorse")
    effort_map = {"trivial": "low", "simple": "low", "standard": "medium", "complex": "high"}
    rec_effort = effort_map[chosen]
    if review_gate:
      rec_effort = "xhigh" if sensitive_scope else "high"
      signals.append(
        "Sensitive-scope gate review uses xhigh reasoning on Sol"
        if sensitive_scope else "Pre-merge gate review uses high reasoning effort"
      )
    return {
      "complexity": chosen, "profile": None, "requires_shell": False,
      "recommended_effort": rec_effort,
      "source": "caller" if requested else "inherited",
      "signals": signals,
      "orchestration": orchestration(None),
    }
  signals = []
  reasoning = profile.get("reasoning")
  low_risk_lookup = (
    profile["kind"] in {"lookup", "documentation", "mechanical"}
    and profile["risk"] == "low"
    and profile["scope"] != "system"
    and reasoning != "high"
  )
  checked_fix = (
    profile["kind"] in {"implementation", "debugging"}
    and profile["scope"] == "bounded"
    and profile["uncertainty"] == "low"
    and profile["risk"] == "low"
    and profile["validation"] == "tests"
    and reasoning != "high"
  )
  bounded_clear_read = (
    profile["kind"] in {"lookup", "documentation", "mechanical", "research", "review"}
    and profile["scope"] == "bounded"
    and profile["uncertainty"] == "low"
    and profile["risk"] == "low"
    and profile["validation"] != "replay"
    and reasoning != "high"
  )
  complex_required = (
    profile["kind"] == "architecture"
    or (profile["risk"] == "high" and profile["uncertainty"] == "high")
    or (profile["scope"] == "system" and (profile["risk"] == "high" or profile["uncertainty"] == "high"))
    or (profile["risk"] == "high" and profile["validation"] == "inspection" and not review_gate)
  )
  if complex_required:
    floor = "complex"
    signals.append(
      "Architecture, system-wide high risk/uncertainty, or unverified high risk requires frontier reasoning"
    )
  elif (review_gate or reasoning == "high" or profile["risk"] in {"medium", "high"}
        or profile["uncertainty"] in {"medium", "high"}
        or profile["scope"] in {"cross-module", "system"}
        or (not checked_fix and not bounded_clear_read)):
    floor = "standard"
    signals.append(
      "Non-mechanical work, cross-module scope, reasoning depth or remaining uncertainty requires a workhorse"
    )
  else:
    floor = "simple"
    signals.append("Bounded, clear and low-risk work can use the fast lane")
    if checked_fix:
      signals.append("Scoped fix has explicit test validation and low uncertainty/risk")
  chosen = max((floor, requested), key=lambda value: LEVELS.get(value, -1))
  if requested == "trivial" and floor == "simple" and not review_gate:
    chosen = "trivial"  # Keep explicitly tiny, low-risk work in the parent.
  if requested and LEVELS[requested] < LEVELS[floor] and chosen != "trivial":
    signals.append("Raised the supplied complexity to the assessment's correctness floor")
  if chosen == "trivial":
    rec_effort = "low"
  elif chosen == "simple":
    rec_effort = "medium" if reasoning == "medium" else "low"
  elif chosen == "standard":
    deep_standard = (
      review_gate
      or reasoning == "high"
      or profile["validation"] == "replay"
      or profile["risk"] == "high"
      or (profile["uncertainty"] == "high" and not low_risk_lookup)
      or profile["scope"] == "system"
      or (profile["kind"] in {"debugging", "review"}
          and (profile["scope"] == "cross-module"
               or (profile["uncertainty"] == "medium" and profile["risk"] == "medium")))
      or (profile["scope"] == "cross-module"
          and profile["uncertainty"] == "medium" and profile["risk"] == "medium")
    )
    rec_effort = "high" if deep_standard else "medium"
    if deep_standard:
      signals.append("Raised workhorse effort to high for deep reasoning/replay/cross-module verification")
  else:
    rec_effort = "high"
  if sensitive_scope and (review_gate or profile["kind"] == "review"):
    rec_effort = "xhigh"
    signals.append("Sensitive-scope review raises effort to xhigh while preserving Sol workhorse lane")
  shell = profile["requires_shell"] or profile["validation"] in {"tests", "replay"}
  return {
    "complexity": chosen, "profile": profile, "requires_shell": shell,
    "recommended_effort": rec_effort,
    "source": "task_profile", "signals": signals, "orchestration": orchestration(profile),
  }


def claude_effort(assessment: dict[str, Any]) -> str:
  """Reserve extra-high automatic reasoning for compound risk or sensitive reviews."""
  profile = assessment.get("profile") or {}
  if (assessment.get("complexity") == "complex" and profile.get("risk") == "high"
      and profile.get("uncertainty") == "high" and profile.get("reasoning") == "high"):
    return "xhigh"
  return assessment.get("recommended_effort", "")


def input_schema() -> dict[str, Any]:
  """Expose assessment fields at the tool boundary so Claude can reason once in its current turn."""
  choices = {"kind": KINDS, "scope": SCOPES, "uncertainty": RATINGS, "risk": RATINGS, "validation": VALIDATIONS}
  hints = {
    "scope": "bounded, cross-module, or system (system only for repo/pipeline-wide changes).",
    "uncertainty": "low, medium, or high unknowns.",
    "risk": "low, medium, or high regression risk (reserve high+high or unverified high for Astra).",
  }
  props = {
    k: {
      "type": "string",
      "enum": sorted(v),
      **({"description": hints[k]} if k in hints else {}),
    }
    for k, v in choices.items()
  }
  return {
    "anyOf": [
      {"type": "null"},
      {
        "type": "object",
        "additionalProperties": False,
        "required": list(choices),
        "properties": {
          **props,
          "reasoning": {"type": "string", "enum": sorted(RATINGS)},
          "requires_shell": {"type": "boolean"},
          "reason": {"type": "string", "maxLength": 600},
        },
      },
    ],
  }
