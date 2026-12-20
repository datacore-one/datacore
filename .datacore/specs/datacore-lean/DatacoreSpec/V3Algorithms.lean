import Std

/-!
# v3 algorithm contracts at 7ba586cf

Branch models of algos/{hlc,scheduler,capability,resilience,dag}.py.
Time is mathematical integer time (finite numeric Python inputs); HLC omits
actor because strict advance in (physical, logical) dominates any actor.
Nonce persistence is an atomic insert-or-refuse oracle; no cryptographic
algorithm, entropy, collision resistance or signature hardness is modelled.
The capability model starts after a trusted signature verifier returns.
LeaseTable is the sequential in-memory implementation, not a distributed lock.
DAG selection recomputes remaining prerequisites instead of maintaining the
Python indegree counters; its refinement to heapq/counter maintenance is tested
on live code, not proved here. The exhaustive theorem is bounded to 3 vertices.
Mutation evidence: ../v3_policy_algos_mutations.py.
-/
namespace DatacoreSpec.V3Algorithms

structure Clock where
  pt : Int
  lc : Int
  deriving DecidableEq, Repr

def before (a b : Clock) : Prop := a.pt < b.pt ∨ (a.pt = b.pt ∧ a.lc < b.lc)

def tick (c : Clock) (wall : Int) : Clock :=
  if wall > c.pt then ⟨wall, 0⟩ else ⟨c.pt, c.lc + 1⟩

def receive (a b : Clock) (wall : Int) : Clock :=
  let top := max (max a.pt b.pt) wall
  let lc := if top = a.pt ∧ top = b.pt then max a.lc b.lc + 1
    else if top = a.pt then a.lc + 1
    else if top = b.pt then b.lc + 1 else 0
  ⟨top, lc⟩

theorem tick_advances (c : Clock) (wall : Int) :
    before c (tick c wall) ∧ wall ≤ (tick c wall).pt := by
  unfold tick before
  split <;> simp_all <;> omega

theorem receive_dominates (a b : Clock) (wall : Int) :
    before a (receive a b wall) ∧ before b (receive a b wall) ∧
    wall ≤ (receive a b wall).pt := by
  unfold receive before
  simp only
  split <;> (try split) <;> (try split) <;> simp_all <;> omega

structure Lease where
  holder : Nat
  expires : Int
  token : Nat
  deriving DecidableEq, Repr

def acquire (epoch : Nat) (cur : Option Lease) (holder : Nat) (now ttl : Int) : Option Lease :=
  if cur.any (fun c => c.expires > now && c.holder != holder) then none
  else some ⟨holder, now + ttl, epoch + 1⟩

def validWrite (cur : Option Lease) (holder token : Nat) (now : Int) : Bool :=
  cur.any (fun c => c.holder == holder && c.token == token && c.expires > now)

theorem active_other_holder_refused (epoch : Nat) (c : Lease) (holder : Nat) (now ttl : Int)
    (ht : now < c.expires) (hh : c.holder ≠ holder) :
    acquire epoch (some c) holder now ttl = none := by
  simp [acquire, ht, hh]

theorem acquired_token_increases (epoch : Nat) (cur : Option Lease) (holder : Nat)
    (now ttl : Int) (l : Lease) (h : acquire epoch cur holder now ttl = some l) :
    epoch < l.token := by
  unfold acquire at h
  split at h <;> simp_all
  cases h
  simp

theorem stale_or_expired_refused (c : Lease) (holder token : Nat) (now : Int)
    (h : c.token ≠ token ∨ c.expires ≤ now) :
    validWrite (some c) holder token now = false := by
  rcases h with h | h
  · simp [validWrite, h]
  · simp [validWrite, show ¬c.expires > now from by omega]

theorem lease_positive_reachable :
    acquire 7 (some ⟨1, 10, 7⟩) 2 10 5 = some ⟨2, 15, 8⟩ ∧
    validWrite (some ⟨2, 15, 8⟩) 2 8 14 = true := by decide

def consume (seen : List Nat) (nonce : Nat) (storageOk : Bool) : Option (List Nat) :=
  if storageOk && !(seen.contains nonce) then some (nonce :: seen) else none

theorem nonce_replay_refused (seen : List Nat) (nonce : Nat) (storageOk : Bool) :
    consume (nonce :: seen) nonce storageOk = none := by simp [consume]

theorem nonce_storage_error_refused (seen : List Nat) (nonce : Nat) :
    consume seen nonce false = none := by simp [consume]

def capability (typed signed sameScope sameAction useStore storageOk : Bool)
    (expires now : Int) (nonce : Nat) (seen : List Nat) : Option (List Nat) :=
  if !typed || !signed || expires < now || !sameScope || !sameAction then none
  else if useStore then consume seen nonce storageOk else some seen

theorem capability_replay_refused (seen : List Nat) (nonce : Nat) (expiry now : Int) :
    capability true true true true true true expiry now nonce (nonce :: seen) = none := by
  simp [capability, nonce_replay_refused]

theorem capability_scope_action_required (typed signed useStore storageOk : Bool)
    (expires now : Int) (nonce : Nat) (seen : List Nat) :
    capability typed signed false true useStore storageOk expires now nonce seen = none ∧
    capability typed signed true false useStore storageOk expires now nonce seen = none := by
  simp [capability]

-- Exact expiration equality is accepted, and replay prevention is opt-in.
-- This is an API precondition, not a cryptographic claim or a new defect.
theorem capability_without_registry_repeatable :
    capability true true true true false true 10 10 1 [] = some [] := by decide

theorem capability_positive_reachable :
    capability true true true true true true 11 10 1 [] = some [1] := by decide

inductive BreakerState where
  | closed | opened | halfOpen
  deriving DecidableEq, Repr

structure Breaker where
  state : BreakerState
  failures : Nat
  openedAt : Int
  deriving DecidableEq, Repr

def allow (b : Breaker) (now timeout : Int) : Breaker × Bool :=
  if b.state = .closed then (b, true)
  else if b.state = .opened ∧ now - b.openedAt ≥ timeout then
    ({ b with state := .halfOpen }, true)
  else (b, false)

def failure (b : Breaker) (now : Int) (threshold : Nat) : Breaker :=
  let n := b.failures + 1
  if b.state = .halfOpen ∨ n ≥ threshold then ⟨.opened, n, now⟩
  else { b with failures := n }

def success (b : Breaker) : Breaker := { b with failures := 0, state := .closed }

theorem half_open_single_probe (n : Nat) (opened now timeout : Int) :
    (allow ⟨.halfOpen, n, opened⟩ now timeout).2 = false := by simp [allow]

theorem open_cooldown_refuses (n : Nat) (opened now timeout : Int) (h : now - opened < timeout) :
    (allow ⟨.opened, n, opened⟩ now timeout).2 = false := by
  simp [allow, show ¬now - opened ≥ timeout from by omega]

theorem half_open_failure_reopens (n threshold : Nat) (opened now : Int) :
    (failure ⟨.halfOpen, n, opened⟩ now threshold).state = .opened := by simp [failure]

theorem success_resets (b : Breaker) :
    (success b).state = .closed ∧ (success b).failures = 0 := by simp [success]

theorem breaker_probe_reachable :
    allow ⟨.opened, 3, 10⟩ 15 5 = (⟨.halfOpen, 3, 10⟩, true) := by decide

def ready (deps : Nat → List Nat) (done : List Nat) (node : Nat) : Bool :=
  (deps node).all (done.contains ·)

def topo (deps : Nat → List Nat) : Nat → List Nat → List Nat → Option (List Nat)
  | 0, [], done => some done
  | 0, _ :: _, _ => none
  | _ + 1, [], done => some done
  | fuel + 1, pending@(_ :: _), done =>
    match pending.find? (ready deps done) with
    | none => none
    | some node => topo deps fuel (pending.filter (· != node)) (done ++ [node])

theorem ready_requires_every_dependency (deps : Nat → List Nat) (done : List Nat) (node : Nat)
    (h : ready deps done node = true) : ∀ d ∈ deps node, d ∈ done := by
  simpa [ready, List.all_eq_true] using h

def maskDeps (mask node : Nat) : List Nat :=
  [0, 1, 2].filter (fun dep => (mask / 2 ^ (3 * node + dep)) % 2 == 1)

def respects (deps : Nat → List Nat) : List Nat → List Nat → Bool
  | _, [] => true
  | done, n :: rest => (deps n).all (done.contains ·) && respects deps (done ++ [n]) rest

-- Arbitrary graph, arbitrary fuel and initial history: success only extends
-- the history with nodes whose dependencies were already present. This does
-- not assert cycle completeness or correctness of Python's heap counters.
theorem topo_preserves_dependency_order (deps : Nat → List Nat) (fuel : Nat)
    (pending done out : List Nat) (h : topo deps fuel pending done = some out) :
    ∃ suffix, out = done ++ suffix ∧ respects deps done suffix = true := by
  induction fuel generalizing pending done out with
  | zero =>
    cases pending with
    | nil =>
      simp only [topo, Option.some.injEq] at h
      subst out
      exact ⟨[], by simp [respects]⟩
    | cons p ps => simp [topo] at h
  | succ fuel ih =>
    cases pending with
    | nil =>
      simp only [topo, Option.some.injEq] at h
      subst out
      exact ⟨[], by simp [respects]⟩
    | cons p ps =>
      simp only [topo] at h
      cases found : (p :: ps).find? (ready deps done) with
      | none => simp [found] at h
      | some node =>
        simp only [found] at h
        obtain ⟨suffix, eq, valid⟩ := ih _ _ _ h
        refine ⟨node :: suffix, ?_, ?_⟩
        · simpa only [List.append_assoc, List.singleton_append] using eq
        · have selected : ready deps done node = true := List.find?_some found
          simp only [respects, Bool.and_eq_true]
          exact ⟨selected, valid⟩

-- Exhaustive finite specification: every 3-vertex directed graph, including
-- self-loops and cycles. Full arbitrary-size indegree refinement is not proved.
set_option maxRecDepth 8192 in
set_option maxHeartbeats 4000000 in
theorem three_vertex_topo_sound : (List.range 512).all (fun mask =>
    match topo (maskDeps mask) 3 [0, 1, 2] [] with
    | none => true
    | some order => respects (maskDeps mask) [] order && order.length == 3) = true := by decide

theorem topo_cycle_rejected : topo (fun n => if n = 0 then [1] else [0]) 2 [0, 1] [] = none := by decide

theorem topo_dependencies_first :
    topo (fun n => if n = 0 then [1] else []) 2 [0, 1] [] = some [1, 0] := by decide

end DatacoreSpec.V3Algorithms
