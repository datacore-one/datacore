import Std

/-! Projection of taskledger.py _fold_existing/_fold_set at 7ba586cf. Writer identity
includes actor and host; self-review compares actors, releases compare writers.
Only state, holder, worker and title are projected; other mutable fields commute
with the guards. Creation validation, JSON parsing, hashing, files and
distributed arrival order are outside this model. The serial recurrence model
assumes the shared local ledger lock covers each complete operation; lock
implementation and crash recovery are not proved. Each function projects one
replay step; sorting the event stream is external.
-/
namespace DatacoreSpec.V3Ledger

inductive Status where
  | todo | next | waiting | review | deferred | done | cancelled
  deriving DecidableEq, Repr

structure Writer where
  actor : Nat
  host : Nat
  deriving DecidableEq, Repr

structure Task where
  status : Status := .todo
  holder : Option Writer := none
  worker : Option Writer := none
  title : Nat := 0
  deriving DecidableEq, Repr

def final (s : Status) : Bool := s == .done || s == .cancelled
def closing (s : Status) : Bool := s == .review || final s

structure Edit where
  status : Option Status := none
  title : Option Nat := none
  reopen : Bool := false
  deriving DecidableEq, Repr

def sameActor (worker : Option Writer) (writer : Writer) : Bool :=
  worker.any fun w => w.actor == writer.actor

def setTask (t : Task) (w : Writer) (e : Edit) : Task :=
  if final t.status && !e.reopen then t
  else if e.status == some .done && sameActor t.worker w then t
  else
    let status := e.status.getD t.status
    { t with
      status := status
      title := e.title.getD t.title
      holder := if final status then none else t.holder }

def claim (t : Task) (w : Writer) : Task :=
  if final t.status then t
  else if t.holder.isNone then {t with holder := some w, worker := some w} else t

def release (t : Task) (w : Writer) : Task :=
  if t.holder == some w then {t with holder := none} else t

theorem closed_blocks_set (t : Task) (w : Writer) (e : Edit)
    (h : final t.status = true) (hr : e.reopen = false) : setTask t w e = t := by
  simp [setTask, h, hr]

theorem self_done_refused (t : Task) (w : Writer) (e : Edit)
    (hs : e.status = some .done) (hw : sameActor t.worker w = true) :
    setTask t w e = t := by
  simp [setTask, hs, hw]

theorem occupied_claim_unchanged (t : Task) (w old : Writer)
    (h : t.holder = some old) : claim t w = t := by
  simp [claim, h]

theorem closed_claim_unchanged (t : Task) (w : Writer)
    (h : final t.status = true) : claim t w = t := by
  simp [claim, h]

theorem foreign_release_unchanged (t : Task) (w : Writer)
    (h : t.holder ≠ some w) : release t w = t := by
  simp [release, h]

theorem release_keeps_worker (t : Task) (w : Writer) :
    (release t w).worker = t.worker := by
  simp only [release]; split <;> rfl

theorem open_claim_reachable :
    claim {} ⟨7, 1⟩ = {holder := some ⟨7, 1⟩, worker := some ⟨7, 1⟩} := by decide

theorem independent_close_reachable :
    setTask {holder := some ⟨7, 1⟩, worker := some ⟨7, 1⟩} ⟨8, 1⟩
      {status := some .done} = {status := .done, worker := some ⟨7, 1⟩} := by decide

theorem reopen_reachable :
    setTask {status := .done} ⟨8, 1⟩ {status := some .todo, reopen := true} = {} := by decide

theorem actor_not_host_controls_review :
    setTask {worker := some ⟨7, 1⟩} ⟨7, 2⟩ {status := some .done} =
      {worker := some ⟨7, 1⟩} := by decide

/- Historical 7ba586cf recurrence admission ignores the actual fold result. -/
def createsRepeat (before : Task) (requested : Status) (hasRepeat scheduled : Bool) : Bool :=
  closing requested && hasRepeat && !closing before.status && scheduled

theorem refused_done_still_repeats :
    let t : Task := {holder := some ⟨7, 1⟩, worker := some ⟨7, 1⟩}
    setTask t ⟨7, 1⟩ {status := some .done} = t ∧
      createsRepeat t .done true true = true := by decide

/- Ledger.set checks the actual resulting state while holding the local ledger
lock across the old-state read, close event, reread and successor admission.
It is not a crash-atomic or multi-host transaction. -/
def createsRepeatFixed (before after : Task) (requested : Status) (hasRepeat scheduled : Bool) : Bool :=
  createsRepeat before requested hasRepeat scheduled && after.status == requested

theorem resulting_state_mismatch_cannot_repeat (before after : Task) (requested : Status) (r s : Bool)
    (h : after.status ≠ requested) : createsRepeatFixed before after requested r s = false := by
  simp [createsRepeatFixed, h]

theorem accepted_close_repeats :
    createsRepeatFixed {} {status := .review} .review true true = true := by decide

theorem repeated_close_no_duplicate (before after : Task) (requested : Status) (r s : Bool)
    (h : closing before.status = true) : createsRepeatFixed before after requested r s = false := by
  simp [createsRepeatFixed, createsRepeat, h]

/- Historical pre-decision interleaving: a post-append state read could not
establish that this caller's close changed the state. Append released its lock.
Schedule: worker reads TODO; its own DONE is refused; another actor reads TODO,
closes DONE and creates a successor; the worker's delayed read now sees DONE.
Both callers retained an open `before`, so both generate a successor. -/
def finishRepeatCount (before after : Task) (successors : Nat) : Nat :=
  if createsRepeatFixed before after .done true true then successors + 1 else successors

def interleavedCloseCount (before : Task) (worker owner : Writer) : Nat :=
  let afterWorker := setTask before worker {status := some .done}
  let afterOwner := setTask afterWorker owner {status := some .done}
  let ownerCount := finishRepeatCount afterWorker afterOwner 0
  finishRepeatCount before afterOwner ownerCount

theorem interleaved_refusal_can_duplicate_successor :
    let before : Task := {holder := some ⟨7, 1⟩, worker := some ⟨7, 1⟩}
    setTask before ⟨7, 1⟩ {status := some .done} = before ∧
      interleavedCloseCount before ⟨7, 1⟩ ⟨8, 1⟩ = 2 := by decide

/- Current local lock serializes complete DONE operations. Each operation
reads the preceding operation's task, never its stale pre-close snapshot.
This projects an existing scheduled repeater with no key-admission failure,
no intervening reopen/edit, and no crash between the two durable appends.
Key refusal can only suppress successor creation; it does not add one. -/
def serialClose (state : Task × Nat) (w : Writer) : Task × Nat :=
  let after := setTask state.1 w {status := some .done}
  (after, finishRepeatCount state.1 after state.2)

def repeatBound (state : Task × Nat) : Prop :=
  state.2 ≤ 1 ∧ (state.2 = 1 → final state.1.status = true)

theorem serialized_closes_at_most_one (writers : List Writer) (before : Task) :
    (writers.foldl serialClose (before, 0)).2 ≤ 1 := by
  have step (state : Task × Nat) (w : Writer) (h : repeatBound state) :
      repeatBound (serialClose state w) := by
    rcases state with ⟨t, n⟩
    cases ht : t.status <;>
      simp [repeatBound, serialClose, setTask, finishRepeatCount, createsRepeatFixed,
        createsRepeat, closing, final, ht] at h ⊢ <;>
      first | assumption | (split <;> simp_all <;> omega)
  have all (ws : List Writer) (state : Task × Nat) (h : repeatBound state) :
      repeatBound (ws.foldl serialClose state) := by
    induction ws generalizing state with
    | nil => exact h
    | cons w rest ih => exact ih (serialClose state w) (step state w h)
  exact (all writers (before, 0) (by simp [repeatBound])).1

theorem serialized_refusal_then_owner_creates_one :
    let before : Task := {holder := some ⟨7, 1⟩, worker := some ⟨7, 1⟩}
    (serialClose (before, 0) ⟨7, 1⟩).2 = 0 ∧
      ([⟨7, 1⟩, ⟨8, 1⟩, ⟨8, 2⟩].foldl serialClose (before, 0)).2 = 1 := by decide

/- Replay ordering is external. Reappend preserves command identity and data,
while n/prev/lc/at are transport fields; no claim about collision resistance. -/
structure Command where
  id : Nat
  kind : Nat
  task : Nat
  data : List (Nat × Nat)
  principal : Nat
  attempt : Option Nat
  fence : Option Nat
  deriving DecidableEq, Repr

structure Envelope where
  command : Command
  seq : Nat
  clock : Nat
  previous : Nat
  deriving DecidableEq, Repr

def rewrap (e : Envelope) (seq clock previous : Nat) : Envelope :=
  {e with seq := seq, clock := clock, previous := previous}

theorem rewrap_preserves_command (e : Envelope) (s c p : Nat) :
    (rewrap e s c p).command = e.command := by rfl

/- Sync inspection result: None is an unsuccessful git rev-list/diff-tree, not
an empty list. Paths and verified-commit classification are external inputs. -/
def inspectionAllowsHistorical (badPaths : Option (List Nat)) : Bool :=
  (badPaths.getD []).isEmpty

theorem unknown_inspection_allowed_historically :
    inspectionAllowsHistorical none = true := by decide

def inspectionAllows (badPaths : Option (List Nat)) : Bool :=
  match badPaths with
  | none => false
  | some paths => paths.isEmpty

theorem unknown_inspection_refuses : inspectionAllows none = false := by decide

theorem clean_inspection_reachable : inspectionAllows (some []) = true := by decide

theorem nonempty_inspection_refuses (p : Nat) (ps : List Nat) :
    inspectionAllows (some (p :: ps)) = false := by rfl

end DatacoreSpec.V3Ledger
