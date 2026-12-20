/-!
# Knowledge — current context layering and output preflight

V3 reconciliation (main 7ba586cf): only ContextMerge covers live core code.
Its implementation is now `context/guards.py` and `context/compose.py`,
reexported by `context_merge.py`; registry injection in `context/tables.py`
is not proved. Other sections are preserved only in historical/v2.
The git/visibility classifications remain oracles. The live composer checks
ALL selected outputs before starting its write loop; `outputsSafeV3` models
that guard. It does not claim atomic multi-file writes, filesystem race
freedom, or that a dry-run preview enforces the write guards.

The git/visibility classifications are supplied by the caller; those
classifiers are not proved here. Text is an opaque list of layers.
-/

namespace DatacoreSpec.Knowledge

/-! ## 1. `context_merge.py` — DIP-0002 layering -/
namespace ContextMerge

inductive Level | pub | space | team | priv
  deriving DecidableEq, Repr

/-- `LAYERS`, in order. -/
def layers : List Level := [.pub, .space, .team, .priv]

/-- `merge_context`, content only: the existing layers concatenated in `LAYERS`
order (markers and `strip()` omitted: they add or trim whitespace around a
layer, never remove another layer's text). -/
def merge {α : Type} (present : Level → Option (List α)) : List α :=
  (layers.filterMap present).flatten

/-- DIP-0002 "Resolved Questions" 1: composition is additive. Every existing
layer's text appears in the output, contiguous; no layer overrides another.
(The module comment "later layers extend/override" was corrected to "extend".) -/
theorem layer_survives {α : Type} (present : Level → Option (List α)) (l : Level)
    (c : List α) (h : present l = some c) : c <:+: merge present := by
  apply List.infix_of_mem_flatten
  rw [List.mem_filterMap]
  exact ⟨l, by cases l <;> simp [layers], h⟩

/-- What `output_untracked_refusal` learns from git about the output path. -/
inductive Git
  | ignored     -- `check-ignore` exit 0 (a tracked path is never reported ignored)
  | notIgnored  -- exit 1: git would track it
  | noRepo      -- `rev-parse` says: not a git repository
  | failed      -- anything else, including git missing: unknown
  deriving DecidableEq, Repr

def hasPrivate {α : Type} (present : Level → Option (List α)) : Bool := (present .priv).isSome
def anyLayer {α : Type} (present : Level → Option (List α)) : Bool :=
  layers.any (fun l => (present l).isSome)

/-- Where a file holding PRIVATE text may live. -/
def allowed : Git → Bool
  | .ignored => true
  | .noRepo => true
  | _ => false

/-- `rebuild_context` before the fix: it writes whenever a layer exists. -/
def oldWrites {α : Type} (present : Level → Option (List α)) (_g : Git) : Bool := anyLayer present

/-- After the fix: a composed file with a PRIVATE layer is written only where
git will not track it. -/
def newWrites {α : Type} (present : Level → Option (List α)) (g : Git) : Bool :=
  anyLayer present && (!hasPrivate present || allowed g)

/-- A leak: the file is written, contains the PRIVATE layer (by
`layer_survives`), and git would (or might) track it. -/
def leaks {α : Type} (writes : Bool) (present : Level → Option (List α)) (g : Git) : Prop :=
  writes = true ∧ hasPrivate present = true ∧ allowed g = false

/-- Refutation of the old code: base + local in a repo without a `.gitignore`
line for `CLAUDE.md`. Replayed in `test_private_layer_is_not_written_where_git_would_track_it`. -/
theorem old_leaks :
    ∃ (present : Level → Option (List Nat)) (g : Git), leaks (oldWrites present g) present g :=
  ⟨fun l => if l = .priv then some [1] else none, .notIgnored, rfl, rfl, rfl⟩

theorem new_never_leaks {α : Type} (present : Level → Option (List α)) (g : Git) :
    ¬ leaks (newWrites present g) present g := by
  intro ⟨hw, hp, ha⟩
  simp [newWrites, hp, ha] at hw

/-- The fix costs nothing where there is nothing private, or where git ignores
the output (all four live composed files with a local layer, checked). -/
theorem new_writes_when_safe {α : Type} (present : Level → Option (List α)) (g : Git)
    (h : hasPrivate present = false ∨ allowed g = true) :
    newWrites present g = anyLayer present := by
  rcases h with h | h <;> simp [newWrites, h]

/-! ### SPACE/TEAM layers in public repositories (owner decision D6, 2026-09-23)

`shared_layer_refusal`: a composed file holding a SPACE or TEAM layer is not
written where git would track it in a repository with a public remote. Public
is the pre-push hook's test (a remote's org/name in `protected_repos`), and
when it cannot be told, the write is refused. `newWrites` above is the
previous fix (PRIVATE only); `newWritesD6` is the code now. -/

/-- What `public_remotes` learns. `unknown`: policy unreadable, git failing. -/
inductive Vis | pub | priv | unknown
  deriving DecidableEq, Repr

def hasShared {α : Type} (present : Level → Option (List α)) : Bool :=
  (present .space).isSome || (present .team).isSome

/-- Where a file holding SPACE/TEAM text may live. -/
def allowedShared : Git → Vis → Bool
  | .ignored, _ => true
  | .noRepo, _ => true
  | .notIgnored, v => v == .priv
  | .failed, _ => false

def newWritesD6 {α : Type} (present : Level → Option (List α)) (g : Git) (v : Vis) : Bool :=
  newWrites present g && (!hasShared present || allowedShared g v)

/-- A publication: the file is written, holds SPACE/TEAM text, git tracks it (or
might), and the repository is public (or might be). -/
def publishes {α : Type} (writes : Bool) (present : Level → Option (List α)) (g : Git) (v : Vis) : Prop :=
  writes = true ∧ hasShared present = true ∧ allowedShared g v = false

/-- The previous fix wrote a tracked base + space file in a public repo
(replayed: `test_d6_space_layer_refused_in_a_tracked_file_of_a_public_repo`). -/
theorem prev_fix_publishes_space :
    ∃ (present : Level → Option (List Nat)) (g : Git) (v : Vis),
      publishes (newWrites present g) present g v :=
  ⟨fun l => if l = .space then some [1] else none, .notIgnored, .pub, rfl, rfl, rfl⟩

/-- **D6.** Never publishes SPACE/TEAM text, and still never leaks PRIVATE. -/
theorem d6_never_publishes {α : Type} (present : Level → Option (List α)) (g : Git) (v : Vis) :
    ¬ publishes (newWritesD6 present g v) present g v ∧ ¬ leaks (newWritesD6 present g v) present g := by
  constructor
  · intro ⟨hw, hs, ha⟩
    simp [newWritesD6, hs, ha] at hw
  · intro ⟨hw, hp, ha⟩
    simp [newWritesD6, newWrites, hp, ha] at hw

/-- Unknown visibility of a tracked output refuses a SPACE/TEAM file. -/
theorem d6_unknown_refuses {α : Type} (present : Level → Option (List α))
    (h : hasShared present = true) : newWritesD6 present .notIgnored .unknown = false := by
  simp [newWritesD6, h, allowedShared]

/-- Both non-public layers count: a SPACE-only or a TEAM-only composition is
refused in a tracked file of a public repository. -/
theorem d6_space_and_team_count (c : List Nat) :
    newWritesD6 (fun l => if l = .space then some c else none) .notIgnored .pub = false ∧
    newWritesD6 (fun l => if l = .team then some c else none) .notIgnored .pub = false := by
  simp [newWritesD6, hasShared, allowedShared]

/-- D6 changes nothing where there is no SPACE/TEAM layer, where git ignores the
output, where there is no repository, or where the repository is known private. -/
theorem d6_writes_when_safe {α : Type} (present : Level → Option (List α)) (g : Git) (v : Vis)
    (h : hasShared present = false ∨ allowedShared g v = true) :
    newWritesD6 present g v = newWrites present g := by
  rcases h with h | h <;> simp [newWritesD6, h]

end ContextMerge

namespace ContextMerge

/-- `_check_output_refusals`: reject the batch if any selected output is unsafe.
Empty output batches are unreachable through rebuild_context, which always
selects the primary output; the general list definition is convenient. -/
def outputsSafeV3 {α : Type} (present : Level → Option (List α)) : List (Git × Vis) → Bool
  | [] => true
  | (g, v) :: rest =>
    ((!hasPrivate present || allowed g) && (!hasShared present || allowedShared g v)) &&
      outputsSafeV3 present rest

theorem v3_each_selected_output_safe {α : Type} (present : Level → Option (List α))
    (outs : List (Git × Vis)) (g : Git) (v : Vis)
    (h : outputsSafeV3 present outs = true) (hm : (g, v) ∈ outs) :
    (!hasPrivate present || allowed g) = true ∧
    (!hasShared present || allowedShared g v) = true := by
  induction outs with
  | nil => simp at hm
  | cons p ps ih =>
    simp only [outputsSafeV3, Bool.and_eq_true] at h
    rcases List.mem_cons.mp hm with he | ht
    · cases he; exact h.1
    · exact ih h.2 ht

theorem v3_refuses_unsafe_twin :
    outputsSafeV3 (fun l => if l = .priv then some [1] else none)
      [(.ignored, .priv), (.notIgnored, .priv)] = false := by decide

theorem v3_safe_twins_reachable :
    outputsSafeV3 (fun l => if l = .priv then some [1] else none)
      [(.ignored, .pub), (.ignored, .unknown)] = true := by decide
end ContextMerge

end DatacoreSpec.Knowledge
