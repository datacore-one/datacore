import Std

/-! Control-flow projections of taskrun_ops/approval.py, runner.py and result_publish.py
at 7ba586cf. Actor classification, canary validation, parse correctness, clock and
filesystem atomicity are assumptions supplied by the surrounding implementation.
No proof here establishes approval token authenticity or cryptographic strength.
-/
namespace DatacoreSpec.V3Runner

structure Approval where
  approvedAt : Option Nat := none
  changedAt : Nat := 0
  creator : Nat := 0
  standing : Option Nat := none
  deriving DecidableEq, Repr

structure ApprovalEvent where
  who : Nat
  person : Bool := false
  contentChange : Bool := false
  token : Option Nat := none
  standingWritten : Bool := false
  namesPerson : Bool := false
  cosAllowed : Bool := false
  personAssigned : Bool := false
  deriving DecidableEq, Repr

def tokenApproves (s : Approval) (e : ApprovalEvent) : Bool :=
  if !e.person && e.who == s.creator then false
  else if e.token.isSome && e.token == s.standing && !e.person then false
  else e.namesPerson || e.cosAllowed

def approvalStep (s : Approval) (e : ApprovalEvent) (idx : Nat) : Approval :=
  {s with
    changedAt := if e.contentChange && !e.person then idx else s.changedAt
    approvedAt := if tokenApproves s e || e.personAssigned then some idx else s.approvedAt
    standing := if e.token.isSome || e.standingWritten then e.token else s.standing}

def approved (s : Approval) : Bool := s.approvedAt.any fun a => s.changedAt ≤ a

def repeatApproved (sourceOK sameRunner person : Bool) : Bool :=
  sourceOK && (sameRunner || person)

theorem creator_cannot_self_approve (s : Approval) (e : ApprovalEvent)
    (h : e.person = false) (hc : e.who = s.creator) : tokenApproves s e = false := by
  simp [tokenApproves, h, hc]

theorem standing_stamp_not_fresh (s : Approval) (e : ApprovalEvent)
    (h : e.person = false) (ht : e.token.isSome = true) (hs : e.token = s.standing) :
    tokenApproves s e = false := by
  simp only [tokenApproves, h, ht]
  simp [hs]

theorem repeat_needs_source (runner person : Bool) :
    repeatApproved false runner person = false := by simp [repeatApproved]

theorem repeat_needs_trusted_creator (sourceOK : Bool) :
    repeatApproved sourceOK false false = false := by simp [repeatApproved]

theorem edit_invalidates_old_approval :
    approved (approvalStep {approvedAt := some 1, creator := 3, standing := some 9}
      {who := 4, contentChange := true, token := some 9, namesPerson := true} 2) = false := by decide

theorem person_reapproval_reachable :
    approved (approvalStep {approvedAt := some 1, changedAt := 2, creator := 3, standing := some 9}
      {who := 9, person := true, token := some 9, namesPerson := true} 3) = true := by decide

inductive Outcome where
  | finished | unknown | limit | login
  deriving DecidableEq, Repr
inductive Result where
  | held | plan | review | failed
  deriving DecidableEq, Repr

def settle (escaped : Bool) (outcome : Outcome) (planOnly checkPass fenceValid : Bool) : Result :=
  if escaped then .held
  else if outcome == .login then .failed
  else if outcome != .finished then .held
  else if planOnly then .plan
  else if !checkPass then .failed
  else if !fenceValid then .held
  else .review

theorem plans_cannot_review (escaped : Bool) (o : Outcome) (c f : Bool) :
    settle escaped o true c f ≠ .review := by
  cases escaped <;> cases o <;> simp [settle]

theorem fenced_cannot_review (escaped : Bool) (o : Outcome) (p c : Bool) :
    settle escaped o p c false ≠ .review := by
  cases escaped <;> cases o <;> cases p <;> cases c <;> decide

theorem escaped_cannot_review (o : Outcome) (p c f : Bool) :
    settle true o p c f = .held := by simp [settle]

theorem review_reachable : settle false .finished false true true = .review := by decide

structure Lease where
  holder : Nat
  token : Nat
  expires : Nat
  deriving DecidableEq, Repr

def validates (lease : Option Lease) (holder token now : Nat) : Bool :=
  lease.any fun l => l.holder == holder && l.token == token && now < l.expires

def commit (lease : Option Lease) (holder token now old new : Nat) : Nat :=
  if validates lease holder token now then new else old

theorem stale_token_preserves_bytes (l : Lease) (h t now old new : Nat)
    (ht : l.token ≠ t) : commit (some l) h t now old new = old := by
  simp [commit, validates, ht]

theorem expired_preserves_bytes (l : Lease) (h t now old new : Nat)
    (he : l.expires ≤ now) : commit (some l) h t now old new = old := by
  simp [commit, validates, Nat.not_lt_of_ge he]

theorem wrong_holder_preserves_bytes (l : Lease) (h t now old new : Nat)
    (hh : l.holder ≠ h) : commit (some l) h t now old new = old := by
  simp [commit, validates, hh]

theorem valid_publication_reachable : commit (some ⟨7, 3, 110⟩) 7 3 100 0 42 = 42 := by decide

/- External store adapters must both return exact True and run the callback.
This establishes reporting consistency, conditional on the store honoring its
atomic validate+commit protocol; a malicious callback is not undone. -/
def externalSuccess (exactTrue callbackRan : Bool) : Bool := exactTrue && callbackRan

theorem external_success_requires_callback (ok : Bool) : externalSuccess ok false = false := by
  simp [externalSuccess]

/- Historical 7ba586cf runner calls the executor with the refreshed task but passes the
original selection to _finish_task. A changed check is therefore not rebound. -/
def finishingCheck (selectedCheck _currentCheck : Bool) : Bool := selectedCheck

theorem stale_check_can_review :
    finishingCheck true false = true ∧
    settle false .finished false (finishingCheck true false) true = .review := by decide

/- Reconciled runner derives approval and task from one event snapshot; this
same task is then passed to execution and finishing. Later live edits do not
silently replace the execution contract. -/
def finishingCheckFixed (_selectedCheck snapshotCheck : Bool) : Bool := snapshotCheck

theorem snapshot_check_used (selected current : Bool) :
    finishingCheckFixed selected current = current := by rfl

theorem failed_snapshot_cannot_review (selected plan fence : Bool) :
    settle false .finished plan (finishingCheckFixed selected false) fence ≠ .review := by
  cases selected <;> cases plan <;> cases fence <;> decide

end DatacoreSpec.V3Runner
