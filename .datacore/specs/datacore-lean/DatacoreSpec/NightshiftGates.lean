/-!
# Awake-time bounds

Retains the core jobs/awake.py model. Old runner/gate models, including
caller equivalence for the deleted nightshift parser, are in historical/v2.
The sleep-event pairing and wall-clock readings remain abstract inputs.
-/

namespace DatacoreSpec.NightshiftGates

/-! ## Awake age (`jobs/awake.awake_age`) -/
namespace Awake

/-- `asleep_seconds_since`'s pairing loop over sorted (stamp, isSleep) events,
clipping each interval to `[since, now]`. -/
def asleepLoop (since now : Int) : Option Int → List (Int × Bool) → Int
  | _, [] => 0
  | none, (t, true) :: es => asleepLoop since now (some t) es
  | none, (_, false) :: es => asleepLoop since now none es
  | some a, (_, true) :: es => asleepLoop since now (some a) es
  | some a, (t, false) :: es =>
    let lo := max a since
    let hi := min t now
    (if hi > lo then hi - lo else 0) + asleepLoop since now none es

theorem asleepLoop_nonneg (since now : Int) (st : Option Int) (es : List (Int × Bool)) :
    0 ≤ asleepLoop since now st es := by
  induction es generalizing st with
  | nil => simp [asleepLoop]
  | cons e es ih =>
    obtain ⟨t, k⟩ := e
    cases st <;> cases k <;> simp only [asleepLoop]
    all_goals first | exact ih _ | (have := ih none; split <;> omega)

def asleep (since now : Int) (es : List (Int × Bool)) : Int :=
  if now ≤ since then 0 else min (asleepLoop since now none es) (now - since)

/-- `awake_age`. `failed` models the `except Exception` branch (wall age). -/
def awakeAge (mtime now : Int) (alwaysOn failed : Bool) (es : List (Int × Bool)) : Int :=
  if now - mtime ≤ 0 ∨ alwaysOn = true then now - mtime
  else if failed then now - mtime
  else max 0 ((now - mtime) - asleep mtime now es)

/-- **Proved.** `awake_age` never exceeds the wall age. -/
theorem asleep_bounds (m n : Int) (es : List (Int × Bool)) :
    0 ≤ asleep m n es ∧ (m < n → asleep m n es ≤ n - m) := by
  have h0 := asleepLoop_nonneg m n none es
  unfold asleep
  split <;> constructor <;> (try intro) <;> omega

theorem awake_le_wall (m n : Int) (ao f : Bool) (es) : awakeAge m n ao f es ≤ n - m := by
  have := asleep_bounds m n es
  unfold awakeAge
  split
  · omega
  · split
    · omega
    · omega

/-- **Proved.** For a non-negative wall age, `0 ≤ awake_age ≤ wall_age`. -/
theorem awake_between (m n : Int) (ao f : Bool) (es) (h : 0 ≤ n - m) :
    0 ≤ awakeAge m n ao f es ∧ awakeAge m n ao f es ≤ n - m := by
  refine ⟨?_, awake_le_wall m n ao f es⟩
  unfold awakeAge
  split
  · omega
  · split
    · omega
    · omega

end Awake

end DatacoreSpec.NightshiftGates
