/-!
# Actor identity resolution

Retains the strict/non-strict identity abstraction for actor_identity.py.
The declaration resolver is an oracle. These results do not assert that
every caller uses strict mode. Old fleet/ledger publication and extracted
dev-module tools are preserved in historical/v2, without active imports.
-/

namespace DatacoreSpec.GitFleet

structure Host where
  hostname : Nat
  declared : Option Nat

def actorOld (h : Host) : Nat := h.hostname
def actorNew (h : Host) : Nat := h.declared.getD h.hostname

/-- Each host appends its first event at seq 0 of `<actor>.jsonl`. Same actor
on two hosts ⇒ same `(actor, 0)` key with different contents: a fork. -/
theorem actor_old_forks :
    ∃ a b : Host, a ≠ b ∧ actorOld a = actorOld b ∧ actorNew a ≠ actorNew b :=
  ⟨⟨5, some 1⟩, ⟨5, some 2⟩, by simp, rfl, by decide⟩

theorem actor_new_distinct (a b : Host) (x y : Nat)
    (ha : a.declared = some x) (hb : b.declared = some y) (hxy : x ≠ y) :
    actorNew a ≠ actorNew b := by
  simp [actorNew, ha, hb, hxy]

/-- The residue, owned by actor_identity's policy: two UNDECLARED hosts with one
short hostname still share a writer (this_actor() falls back to the hostname). -/
theorem actor_new_residue : ∃ a b : Host, a ≠ b ∧ actorNew a = actorNew b :=
  ⟨⟨5, none⟩, ⟨5, some 5⟩, by simp, rfl⟩

def startupActor (h : Host) (explicit : Option Nat) : Option Nat :=
  match explicit with
  | some a => some a
  | none => h.declared

/-- An explicit actor is the caller's choice and is never resolved. -/
theorem explicit_wins (h : Host) (a : Nat) : startupActor h (some a) = some a := rfl

/-- Startup refuses exactly the undeclared hosts. -/
theorem startup_resolves_or_refuses (h : Host) :
    startupActor h none = none ↔ h.declared = none := by
  simp [startupActor]

/-- Never a guess: the startup actor is the explicit one or the declared one. -/
theorem startup_never_guesses (h : Host) (e : Option Nat) (a : Nat)
    (hs : startupActor h e = some a) : e = some a ∨ h.declared = some a := by
  cases e with
  | some x => exact Or.inl hs
  | none => exact Or.inr hs

end DatacoreSpec.GitFleet
