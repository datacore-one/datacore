import Std

/-!
# v3 ABAC policy and shell extraction decision contracts (7ba586cf)

policy/policy_engine.py:132-148; loader.py:53-103;
shell_ast.py:89-168, 180-189, 279-283.

Effects are the three values accepted by the YAML loader. Individual match
predicates and filesystem resolution are inputs; their completeness is NOT
assumed as a conclusion. In particular, proving deny-overrides only says
something about rules the parser/matcher actually finds.

The shell model covers prefix stripping and target classification. shlex,
quoting, variable evaluation, path canonicalisation, wildcard regexes and the
full POSIX grammar are not verified. Owner decision A1 treats unresolved
network arguments as unknown and refuses applicable host-scoped rules. The
classifier is conservative and limited to recognized network commands; no
complete-parser oracle or shell execution is used by a Lean definition.
-/
namespace DatacoreSpec.V3Policy

inductive Effect where
  | allow | ask | deny
  deriving DecidableEq, Repr

def strongest : Effect → Effect → Effect
  | .deny, _ | _, .deny => .deny
  | .ask, _ | _, .ask => .ask
  | .allow, .allow => .allow

def winner : List Effect → Option Effect
  | [] => none
  | e :: es => some (match winner es with
      | none => e
      | some tail => strongest e tail)

def evaluate (parseOk pathOk : Bool) (defaultEffect : Effect) (matched : List Effect) : Effect :=
  if !parseOk || !pathOk then .deny else (winner matched).getD defaultEffect

inductive ParseOutcome where
  | parsed (effects : List Effect)
  | shellError
  | urlValueError
  deriving DecidableEq, Repr

-- v3 audit fix: urlparse's ValueError joins the existing ShellParseError path.
-- The original implementation propagated ValueError; the outer hook already
-- refused exceptions, but direct evaluate()/CLI callers received no Decision.
def evaluateParsed (pathOk : Bool) (defaultEffect : Effect) : ParseOutcome → Effect
  | .parsed effects => evaluate true pathOk defaultEffect effects
  | .shellError => .deny
  | .urlValueError => .deny

theorem url_error_conversion_refuses (pathOk : Bool) (defaultEffect : Effect) :
    evaluateParsed pathOk defaultEffect .urlValueError = .deny := by rfl

theorem deny_wins (es : List Effect) (h : Effect.deny ∈ es) : winner es = some .deny := by
  induction es with
  | nil => simp at h
  | cons e es ih =>
    simp only [List.mem_cons] at h
    rcases h with h | h
    · subst e
      simp [winner]
      cases winner es <;> simp [strongest]
    · simp [winner, ih h]
      cases e <;> rfl

theorem parser_error_refuses (pathOk : Bool) (defaultEffect : Effect) (es : List Effect) :
    evaluate false pathOk defaultEffect es = .deny := by simp [evaluate]

theorem path_error_refuses (parseOk : Bool) (defaultEffect : Effect) (es : List Effect) :
    evaluate parseOk false defaultEffect es = .deny := by simp [evaluate]

theorem matching_deny_overrides (defaultEffect : Effect) (es : List Effect)
    (h : Effect.deny ∈ es) : evaluate true true defaultEffect es = .deny := by
  simp [evaluate, deny_wins es h]

theorem ask_beats_allow : evaluate true true .allow [.allow, .ask] = .ask := by decide

theorem no_match_uses_default (defaultEffect : Effect) :
    evaluate true true defaultEffect [] = defaultEffect := by simp [evaluate, winner]

theorem allow_positive_reachable : evaluate true true .deny [.allow] = .allow := by decide

structure MatchInputs where
  capability : Bool
  tool : Bool
  actor : Bool
  env : Bool
  host : Bool
  path : Bool
  git : Bool
  space : Bool
  deriving DecidableEq, Repr

def ruleMatches (m : MatchInputs) : Bool :=
  !m.capability && m.tool && m.actor && m.env && m.host && m.path && m.git && m.space

theorem capability_layer_excluded (m : MatchInputs) (h : m.capability = true) :
    ruleMatches m = false := by simp [ruleMatches, h]

theorem match_needs_all_gates (m : MatchInputs) (h : ruleMatches m = true) :
    m.tool = true ∧ m.actor = true ∧ m.env = true ∧ m.host = true ∧
    m.path = true ∧ m.git = true ∧ m.space = true := by
  simp only [ruleMatches, Bool.and_eq_true, Bool.not_eq_true'] at h
  exact ⟨h.1.1.1.1.1.1.2, h.1.1.1.1.1.2, h.1.1.1.1.2,
    h.1.1.1.2, h.1.1.2, h.1.2, h.2⟩

def parseEffect (normalized : String) : Option Effect :=
  if normalized = "DENY" then some .deny
  else if normalized = "ASK" then some .ask
  else if normalized = "ALLOW" then some .allow else none

theorem loader_unknown_effect_refused (raw : String)
    (hd : raw ≠ "DENY") (hq : raw ≠ "ASK") (ha : raw ≠ "ALLOW") :
    parseEffect raw = none := by simp [parseEffect, hd, hq, ha]

def loadAccepted (hasFiles uniqueKeys validHeader validFields : Bool) : Bool :=
  hasFiles && uniqueKeys && validHeader && validFields

theorem duplicate_mapping_refused (hasFiles validHeader validFields : Bool) :
    loadAccepted hasFiles false validHeader validFields = false := by simp [loadAccepted]

inductive Token where
  | keyword | assignment | word (name : String)
  deriving DecidableEq, Repr

-- _unwrap_segment's first loop; classification is supplied by the lexer.
def dropPrefix : List Token → List Token
  | .keyword :: rest | .assignment :: rest => dropPrefix rest
  | rest => rest

theorem assignments_not_executables (rest : List Token) :
    dropPrefix (.assignment :: rest) = dropPrefix rest := by rfl

theorem keyword_prefix_preserves_command (rest : List Token) :
    dropPrefix (.keyword :: rest) = dropPrefix rest := by rfl

theorem command_positive_reachable :
    dropPrefix [.assignment, .keyword, .word "ssh", .word "blocked.invalid"] =
      [.word "ssh", .word "blocked.invalid"] := by decide

inductive Target where
  | literal (host : Nat)
  | dynamic
  deriving DecidableEq, Repr

-- _host_from_token has no variable resolver. Target.dynamic denotes "$HOST",
-- which matches neither the URL/IP case nor _HOST_USER_RE.
def extractTarget : Target → Option Nat
  | .literal host => some host
  | .dynamic => none

def restrictedMatch (restricted : List Nat) (target : Target) : Bool :=
  restricted.isEmpty || match extractTarget target with
    | none => true
    | some host => restricted.contains host

def hostEffect (restricted : List Nat) (target : Target) (effect : Effect) : Effect :=
  if !restricted.isEmpty && target == .dynamic then .deny else effect

-- scope is the conjunction of every non-host gate, not merely tool/actor.
-- Unknown host matches become DENY before the usual effect precedence.
def evaluateHostRule (scope : Bool) (restricted : List Nat) (target : Target)
    (effect defaultEffect : Effect) (other : List Effect) : Effect :=
  evaluate true true defaultEffect
    (if scope && restrictedMatch restricted target then hostEffect restricted target effect :: other else other)

theorem literal_restricted_host_matches (host : Nat) :
    restrictedMatch [host] (.literal host) = true := by simp [restrictedMatch, extractTarget]

theorem dynamic_target_refused (restricted : List Nat) (effect defaultEffect : Effect)
    (other : List Effect) (h : restricted.isEmpty = false) :
    evaluateHostRule true restricted .dynamic effect defaultEffect other = .deny := by
  simp [evaluateHostRule, restrictedMatch, extractTarget, hostEffect, h,
    matching_deny_overrides]

theorem unknown_effect_is_deny (restricted : List Nat) (effect : Effect)
    (h : restricted.isEmpty = false) :
    hostEffect restricted .dynamic effect = .deny := by simp [hostEffect, h]

theorem unrestricted_dynamic_preserves_effect (effect : Effect) :
    hostEffect [] .dynamic effect = effect := by simp [hostEffect]

theorem literal_safe_target_reachable :
    evaluateHostRule true [1] (.literal 2) .deny .deny [.allow] = .allow := by decide

theorem unrelated_rule_does_not_refuse :
    evaluateHostRule false [1] .dynamic .deny .deny [.allow] = .allow := by decide

end DatacoreSpec.V3Policy
