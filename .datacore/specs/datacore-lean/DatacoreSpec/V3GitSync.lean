import Std

/-!
Datacore main 7ba586cf: executable control-flow models of sync and semantic merge.
Source map: algos/sync_fsm.py; gitsync_ops/sync.py::_sync_space_attempt;
algos/org_tree_merge.py::_merge_scalar,_merge_one_sided; and
gitsync_ops/merge.py::_new_inbox_entries,_compute_index_entries.

Positive ahead/behind counts are abstracted to Bool. OID equality affects only
the reason string, not the action. Git reads, conflict parsing, and callbacks
are inputs; no claim is made about their reliability or concurrent filesystem
atomicity. The publish model is ONLY the normal space-sync path: blocked sync
can separately call push_ledger. The scalar/node models do not prove the Org
parser, rendering, parent reconstruction, or arbitrary diff-hunk combination.
The inbox counterexample remains accepted by the unchanged low-level function.
Its two production callers now validate unique parsed local IDs before using
that rule; invalid input takes the existing review/general-merge path instead.
-/
namespace DatacoreSpec.V3GitSync

inductive Action where
  | noop | push | fastForward | mergePush | commitSync | hold
  deriving DecidableEq, Repr

def action (ahead behind dirty conflicted : Bool) (_sameTree : Bool) : Action :=
  if conflicted then .hold
  else if dirty then .commitSync
  else if ahead && behind then .mergePush
  else if ahead then .push
  else if behind then .fastForward
  else .noop

theorem conflict_has_priority (a b d same : Bool) :
    action a b d true same = .hold := by
  simp [action]

theorem same_tree_does_not_hide_unpushed_history (same : Bool) :
    action true false false false same = .push := by
  simp [action]

theorem six_actions_reachable :
    action false false false false true = .noop ∧
    action true false false false true = .push ∧
    action false true false false true = .fastForward ∧
    action true true false false true = .mergePush ∧
    action false false true false true = .commitSync ∧
    action false false false true true = .hold := by
  decide

inductive Outcome where
  | current | blocked | synced | retry | networkError
  deriving DecidableEq, Repr

/-- Normal fetched-plan path. Second field says a push was attempted.
Fetch errors/empty remote are handled before this function in Python. -/
def attempt (plan : Action) (incomingLoss mergeOK ahead pushOK rejected moved : Bool) :
    Outcome × Bool :=
  if plan == .hold then (.blocked, false)
  else if plan == .noop then (if moved then .synced else .current, false)
  else if incomingLoss then (.blocked, false)
  else if !mergeOK then (.blocked, false)
  else if !ahead then (if moved then .synced else .current, false)
  else if pushOK then (.synced, true)
  else if rejected then (.retry, true)
  else (.networkError, true)

theorem normal_hold_never_publishes (loss merge ahead ok rejected moved : Bool) :
    attempt .hold loss merge ahead ok rejected moved = (.blocked, false) := by
  simp [attempt]

theorem normal_loss_blocks (merge ahead ok rejected moved : Bool) :
    attempt .mergePush true merge ahead ok rejected moved = (.blocked, false) := by
  simp [attempt]

theorem normal_successful_push_requires_push_ok
    (plan : Action) (loss merge ahead ok rejected moved : Bool)
    (h : attempt plan loss merge ahead ok rejected moved = (.synced, true)) :
    ok = true := by
  cases plan <;> cases loss <;> cases merge <;> cases ahead <;>
    cases ok <;> cases rejected <;> cases moved <;> simp_all [attempt]

theorem normal_publish_reachable :
    attempt .mergePush false true true true false false = (.synced, true) := by
  decide

/-- Scalar merge for a field (strings abstracted injectively as natural values).
The second component is whether a conflict record is appended. -/
def scalar (base ours theirs : Nat) : Nat × Bool :=
  if ours = theirs ∨ theirs = base then (ours, false)
  else if ours = base then (theirs, false)
  else (ours, true)

theorem scalar_conflict_exactly (b o t : Nat) :
    (scalar b o t).2 = true ↔ o ≠ t ∧ t ≠ b ∧ o ≠ b := by
  simp only [scalar]
  split <;> rename_i h
  · simp only [Bool.false_eq_true, false_iff, not_and]
    intro hot htb hob
    exact h.elim hot htb
  · split <;> simp_all

theorem scalar_unilateral_preserved (b t : Nat) : scalar b b t = (t, false) := by
  by_cases h : b = t
  · subst t; simp [scalar]
  · simp [scalar, h, Ne.symm h]

/-- Delete/modify branch after a node existed in base and exactly one side remains. -/
def oneSided (base surviving : Nat) : Option Nat × Bool :=
  if surviving = base then (none, false) else (some surviving, true)

theorem delete_modify_preserves_and_reports (b s : Nat) (changed : s ≠ b) :
    oneSided b s = (some s, true) := by
  simp [oneSided, changed]

theorem delete_unchanged_stays_deleted (b : Nat) : oneSided b b = (none, false) := by
  simp [oneSided]

structure Entry where
  id : Nat
  block : Nat
  deriving DecidableEq, Repr

/-- The two exclusion checks in _new_inbox_entries, before newline normalization.
IDs are present; anonymous-entry fallback keys are outside this model. -/
def added (baseBlocks publishedIDs : List Nat) (ours : List Entry) : List Entry :=
  ours.filter fun e => !(baseBlocks.contains e.block) && !(publishedIDs.contains e.id)

theorem exact_base_block_is_not_reintroduced
    (base published : List Nat) (ours : List Entry) (e : Entry)
    (old : e.block ∈ base) : e ∉ added base published ours := by
  simp [added, List.mem_filter, old]

theorem published_id_is_not_duplicated
    (base published : List Nat) (ours : List Entry) (e : Entry)
    (known : e.id ∈ published) : e ∉ added base published ours := by
  simp [added, List.mem_filter, known]

/-- inbox_merge first checks that every base block remains locally. If local
IDs are unique, a local block with a base ID must be that unchanged base block.
Consequently deleted base IDs cannot enter the appended-new-entry list. -/
theorem unique_ids_prevent_resurrection
    (base ours : List Entry) (published : List Nat) (e : Entry)
    (basePresent : ∀ b ∈ base, b ∈ ours)
    (uniqueIds : ∀ x ∈ ours, ∀ y ∈ ours, x.id = y.id → x = y)
    (fresh : e ∈ added (base.map Entry.block) published ours) :
    e.id ∉ base.map Entry.id := by
  intro oldId
  rcases List.mem_filter.mp fresh with ⟨localEntry, freshBlock⟩
  rcases List.mem_map.mp oldId with ⟨b, inBase, sameId⟩
  have sameEntry : e = b := uniqueIds e localEntry b (basePresent b inBase) sameId.symm
  subst e
  have oldBlock : b.block ∈ base.map Entry.block := List.mem_map.mpr ⟨b, inBase, rfl⟩
  simp [oldBlock] at freshBlock

/-- Real-code replay: base task 1 was removed remotely, but a second differently
worded local block uses the same ID. Block comparison treats it as newly added. -/
theorem duplicate_id_resurrection_counterexample :
    added [10] [] [⟨1, 10⟩, ⟨1, 11⟩] = [⟨1, 11⟩] := by
  decide

/-- Caller dispatch after local entry parsing. Anonymous entries are outside
this model; Python filters absent IDs before checking uniqueness. `none` means
the specialized inbox rule is not called, not that any input bytes are deleted. -/
def checkedAdded (base published : List Nat) (ours : List Entry) : Option (List Entry) :=
  if (ours.map Entry.id).Nodup then some (added base published ours) else none

theorem duplicate_ids_skip_special_merge (base published : List Nat) (ours : List Entry)
    (duplicate : ¬ (ours.map Entry.id).Nodup) :
    checkedAdded base published ours = none := by
  simp [checkedAdded, duplicate]

theorem unique_ids_use_special_merge (base published : List Nat) (ours : List Entry)
    (uniqueIds : (ours.map Entry.id).Nodup) :
    checkedAdded base published ours = some (added base published ours) := by
  simp [checkedAdded, uniqueIds]

theorem checked_merge_keeps_new_capture :
    checkedAdded [10] [] [⟨1, 10⟩, ⟨2, 20⟩] = some [⟨2, 20⟩] := by
  decide

/-- Index replacement is conditional on the current index still matching old HEAD. -/
def indexAfter (oldHead newHead staged : Nat) : Nat :=
  if staged = oldHead then newHead else staged

theorem independent_staging_preserved (old new staged : Nat) (changed : staged ≠ old) :
    indexAfter old new staged = staged := by
  simp [indexAfter, changed]

/-- Append-only old-inode writer after swap. Counts represent line lengths.
cleanup uses the saved `left` result from the scan, not a fresh inode read. -/
structure Transfer where
  live : Nat
  oldInode : Nat
  scanned : Nat
  asidePresent : Bool
  lastScanClean : Bool
  deriving DecidableEq, Repr

inductive TransferEvent where
  | writerAppend | carry | cleanup
  deriving DecidableEq, Repr

def transferStep (s : Transfer) : TransferEvent → Transfer
  | .writerAppend => { s with oldInode := s.oldInode + 1 }
  | .carry => { s with live := s.live + (s.oldInode - s.scanned), scanned := s.oldInode, lastScanClean := true }
  | .cleanup => if s.lastScanClean then { s with asidePresent := false } else s

def transferred (events : List TransferEvent) : Transfer :=
  events.foldl transferStep ⟨1, 1, 1, true, true⟩

theorem late_writer_after_final_scan_counterexample :
    transferred [.carry, .writerAppend, .cleanup] = ⟨1, 2, 1, false, true⟩ := by
  decide

theorem writer_before_final_scan_is_preserved :
    transferred [.writerAppend, .carry, .cleanup] = ⟨2, 2, 2, false, true⟩ := by
  decide

end DatacoreSpec.V3GitSync
