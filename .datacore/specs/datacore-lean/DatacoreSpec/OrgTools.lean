/-!
# Org union merge

Retains the live core org_union_merge.py section. Models of extracted GTD
tools and retired ledger glue are preserved in historical/v2. Heading
contents are opaque; this is not a full parser equivalence proof.
-/

namespace DatacoreSpec.OrgTools

/-! ## 2. `org_union_merge.reconcile` -/

structure Blk where
  level : Nat
  id    : Option Nat
  body  : Nat
  deriving DecidableEq, Repr

/-- The parent of a heading placed after `pre`: the nearest preceding heading
at a shallower level. -/
def parentOf (pre : List Blk) (x : Blk) : Option Blk :=
  pre.reverse.find? (fun b => decide (b.level < x.level))

/-! ### 2a. Structure: where a theirs-only block goes -/

/-- Pre-fix: identified theirs-only blocks are appended at end of file. -/
def oldAppendTheirs (ours theirs : List Blk) : List Blk :=
  ours ++ theirs.filter (fun b => b.id.isSome && !(ours.any (fun o => o.id == b.id)))

/-- The survey counterexample: theirs has child `c` under `p`; ours has `p, q`.
After the old merge `c` sits under `q`. -/
theorem old_union_reparents :
    let p : Blk := ⟨1, some 1, 0⟩
    let q : Blk := ⟨1, some 2, 0⟩
    let c : Blk := ⟨2, some 3, 0⟩
    oldAppendTheirs [p, q] [p, c, q] = [p, q, c] ∧
    parentOf [p] c = some p ∧ parentOf [p, q] c = some q := by decide

/-- `(descendants, rest)` of a heading at level `lvl`: the maximal run of
deeper headings. Mirrors `while _level(out[end]) > level: end += 1`. -/
def splitDesc (lvl : Nat) : List Blk → List Blk × List Blk
  | [] => ([], [])
  | b :: bs => if lvl < b.level then ((splitDesc lvl bs).1.cons b, (splitDesc lvl bs).2)
               else ([], b :: bs)

theorem splitDesc_append (lvl : Nat) (r : List Blk) :
    (splitDesc lvl r).1 ++ (splitDesc lvl r).2 = r := by
  induction r with
  | nil => rfl
  | cons b bs ih => simp only [splitDesc]; split <;> simp [ih]

theorem splitDesc_deep (lvl : Nat) (r : List Blk) : ∀ b ∈ (splitDesc lvl r).1, lvl < b.level := by
  induction r with
  | nil => intro b hb; cases hb
  | cons c cs ih =>
    simp only [splitDesc]; split
    · rename_i h; intro b hb
      rcases List.mem_cons.mp hb with rfl | hb
      · exact h
      · exact ih b hb
    · intro b hb; cases hb

theorem splitDesc_rest_head (lvl : Nat) (r : List Blk) (y : Blk) (ys : List Blk)
    (h : (splitDesc lvl r).2 = y :: ys) : y.level ≤ lvl := by
  induction r with
  | nil => simp [splitDesc] at h
  | cons c cs ih =>
    simp only [splitDesc] at h; split at h
    · exact ih h
    · simp at h; rw [← h.1]; omega

/-- Post-fix placement: the new block goes at the end of its anchor's subtree. -/
def insertUnder (pre : List Blk) (P : Blk) (rest : List Blk) (x : Blk) : List Blk :=
  pre ++ P :: ((splitDesc P.level rest).1 ++ x :: (splitDesc P.level rest).2)

/-- Inserting never loses or invents a block: the result is the old list with
`x` added. -/
theorem insertUnder_mem (pre rest : List Blk) (P x b : Blk) :
    b ∈ insertUnder pre P rest x ↔ b = x ∨ b ∈ pre ++ P :: rest := by
  have h := splitDesc_append P.level rest
  have e : b ∈ pre ++ P :: rest ↔ b ∈ pre ++ P :: ((splitDesc P.level rest).1 ++ (splitDesc P.level rest).2) := by
    rw [h]
  rw [e]
  simp only [insertUnder, List.mem_append, List.mem_cons]
  constructor
  · rintro (h | h | h | h | h) <;> simp [h]
  · rintro (h | h | h | h | h) <;> simp [h]

/-- The placed block's parent is its anchor (when it sits one level below it). -/
theorem insertUnder_parent (pre rest : List Blk) (P x : Blk) (hx : x.level = P.level + 1) :
    parentOf (pre ++ P :: (splitDesc P.level rest).1) x = some P := by
  unfold parentOf
  have hd := splitDesc_deep P.level rest
  have : (splitDesc P.level rest).1.reverse.find? (fun b => decide (b.level < x.level)) = none := by
    rw [List.find?_eq_none]
    intro b hb
    have := hd b (List.mem_reverse.mp hb)
    simp; omega
  rw [List.reverse_append, List.reverse_cons, List.append_assoc, List.find?_append, this]
  simp [hx]

/-- The same, stated on `insertUnder` itself: in the merged list, the heading
nearest before `x` at a shallower level is the anchor. -/
theorem insertUnder_places_under_anchor (pre rest : List Blk) (P x : Blk)
    (hx : x.level = P.level + 1) :
    ∃ A B, insertUnder pre P rest x = A ++ x :: B ∧ parentOf A x = some P :=
  ⟨pre ++ P :: (splitDesc P.level rest).1, (splitDesc P.level rest).2,
   by simp [insertUnder], insertUnder_parent pre rest P x hx⟩

theorem parentOf_skip (A B : List Blk) (x y : Blk)
    (h : ¬ x.level < y.level ∨ ∃ z ∈ B, z.level < y.level) :
    parentOf (A ++ x :: B) y = parentOf (A ++ B) y := by
  unfold parentOf
  simp only [List.reverse_append, List.reverse_cons, List.append_assoc, List.find?_append]
  rcases h with h | ⟨z, hz, hzy⟩
  · simp [List.find?, h]
  · cases hB : B.reverse.find? (fun b => decide (b.level < y.level)) with
    | some w => simp
    | none =>
      rw [List.find?_eq_none] at hB
      exact absurd (by simpa using hzy) (hB z (List.mem_reverse.mpr hz))

/-- Placing `x` changes no other block's parent: the prefix up to `x` is
untouched, and every block after `x` resolves to the same parent as before. -/
theorem insertUnder_keeps_later_parents (pre rest post1 post2 : List Blk) (P x y : Blk)
    (hx : x.level = P.level + 1)
    (hpost : (splitDesc P.level rest).2 = post1 ++ y :: post2) :
    parentOf (pre ++ P :: (splitDesc P.level rest).1 ++ x :: post1) y =
    parentOf (pre ++ P :: (splitDesc P.level rest).1 ++ post1) y := by
  apply parentOf_skip
  cases post1 with
  | nil =>
    have := splitDesc_rest_head P.level rest y post2 (by simpa using hpost)
    left; omega
  | cons z zs =>
    have hz := splitDesc_rest_head P.level rest z (zs ++ y :: post2) (by simpa using hpost)
    by_cases hy : y.level ≤ P.level
    · left; omega
    · right; exact ⟨z, by simp, by omega⟩

/-! ### 2a'. Decision G12: create the missing heading, never an unrelated parent

The owner's note: "a new heading should be created, don't put under random
heading". `insertUnder` keeps the parent only when the block sits exactly one
level below its anchor (`insertUnder_parent`). When theirs skips a level, or
the anchor sits at or below the block's level, `place` now creates the missing
heading(s). Proved: the placed block's parent always carries its
theirs-parent's text (`placeTheirs_parent_text`); nothing is lost
(`placeTheirs_keeps`) and nothing is invented beyond `x` and id-less created
headings (`placeTheirs_new`); the plain branch is the old placement
(`placeTheirs_plain`), and created headings change no later block's parent
(`placeTheirs_keeps_later_parents`). Heading text is `Blk.body` here; the
anchor stands for theirs' parent by identity, so `hA : A.body = pt`. -/


/-- Pre-G12, under a level skip: theirs `* P / *** x`, ours `* P / ** y`.
`x` goes to the end of `P`'s subtree and reads as a child of `y`, whose text
is not `P`'s. -/
theorem old_skip_under_unrelated :
    let P : Blk := ⟨1, none, 7⟩
    let y : Blk := ⟨2, none, 8⟩
    let x : Blk := ⟨3, some 1, 9⟩
    insertUnder [] P [y] x = [P, y, x] ∧ parentOf [P, y] x = some y ∧ y.body ≠ P.body := by
  decide

/-- A created heading: level `m`, no `:ID:`, text `t`. -/
def hdr (m t : Nat) : Blk := ⟨m, none, t⟩

/-- Created headings for levels `lo .. hi-1`. The intermediate ones take
`anc m` (theirs' ancestor text at level `m`, else the parent's), the last one
(level `hi - 1`) the parent's text `pt`. -/
def mkChainMid (anc : Nat → Nat) (lo hi : Nat) : List Blk :=
  (List.range (hi - 1 - lo)).map (fun i => hdr (lo + i) (anc (lo + i)))

def mkChain (anc : Nat → Nat) (pt lo hi : Nat) : List Blk :=
  mkChainMid anc lo hi ++ [hdr (hi - 1) pt]

/-- Mirrors `place` in `org_union_merge.reconcile` for one theirs-only block
`x`, with anchor `A` (the output entry standing for its theirs-parent, or the
created stand-in) in the current output `pre ++ A :: rest`:
* nothing in `A`'s subtree is shallower than `x`: insert at its end (as before);
* `A` is shallower but something is in the way: create levels `A+1 .. x-1`
  at the end of `A`'s subtree, then `x`;
* `A` is not shallower than `x`: create levels `1 .. x-1` at end of file. -/
def placeTheirs (anc : Nat → Nat) (pt : Nat) (pre : List Blk) (A : Blk)
    (rest : List Blk) (x : Blk) : List Blk :=
  if A.level < x.level then
    if (splitDesc A.level rest).1.all (fun b => decide (x.level ≤ b.level)) then
      pre ++ A :: ((splitDesc A.level rest).1 ++ x :: (splitDesc A.level rest).2)
    else
      pre ++ A :: ((splitDesc A.level rest).1 ++
        (mkChain anc pt (A.level + 1) x.level ++ x :: (splitDesc A.level rest).2))
  else pre ++ A :: rest ++ (mkChain anc pt 1 x.level ++ [x])

theorem parentOf_snoc (B : List Blk) (h x : Blk) (hl : h.level < x.level) :
    parentOf (B ++ [h]) x = some h := by
  simp [parentOf, hl]

theorem parentOf_over (pre d : List Blk) (A x : Blk) (hA : A.level < x.level)
    (hd : ∀ b ∈ d, x.level ≤ b.level) : parentOf (pre ++ A :: d) x = some A := by
  unfold parentOf
  have : d.reverse.find? (fun b => decide (b.level < x.level)) = none := by
    rw [List.find?_eq_none]
    intro b hb
    have := hd b (List.mem_reverse.mp hb)
    simp; omega
  rw [List.reverse_append, List.reverse_cons, List.append_assoc, List.find?_append, this]
  simp [hA]

/-- The plain branch is the pre-G12 placement. -/
theorem placeTheirs_plain (anc : Nat → Nat) (pt : Nat) (pre rest : List Blk) (A x : Blk)
    (hA : A.level < x.level)
    (hd : (splitDesc A.level rest).1.all (fun b => decide (x.level ≤ b.level)) = true) :
    placeTheirs anc pt pre A rest x = insertUnder pre A rest x := by
  simp [placeTheirs, insertUnder, hA, hd]

/-- **Decision G12.** Every theirs-only block ends up under a heading whose
text is its theirs-parent's: the anchor (which stands for that parent) or a
created heading carrying the parent's text. -/
theorem placeTheirs_parent_text (anc : Nat → Nat) (pt : Nat) (pre rest : List Blk)
    (A x : Blk) (hA : A.body = pt) (hx : 0 < x.level) :
    ∃ B C h, placeTheirs anc pt pre A rest x = B ++ x :: C ∧
      parentOf B x = some h ∧ h.body = pt := by
  unfold placeTheirs
  by_cases hl : A.level < x.level
  · by_cases hd : (splitDesc A.level rest).1.all (fun b => decide (x.level ≤ b.level)) = true
    · refine ⟨pre ++ A :: (splitDesc A.level rest).1, (splitDesc A.level rest).2, A, ?_, ?_, hA⟩
      · simp [hl, hd]
      · apply parentOf_over _ _ _ _ hl
        intro b hb
        have := List.all_eq_true.mp hd b hb
        simpa using this
    · refine ⟨pre ++ A :: ((splitDesc A.level rest).1 ++ mkChainMid anc (A.level + 1) x.level)
          ++ [hdr (x.level - 1) pt], (splitDesc A.level rest).2, hdr (x.level - 1) pt, ?_, ?_, rfl⟩
      · simp [hl, hd, mkChain]
      · exact parentOf_snoc _ _ _ (by simp [hdr]; omega)
  · refine ⟨pre ++ A :: rest ++ mkChainMid anc 1 x.level ++ [hdr (x.level - 1) pt], [],
        hdr (x.level - 1) pt, ?_, ?_, rfl⟩
    · simp [hl, mkChain]
    · exact parentOf_snoc _ _ _ (by simp [hdr]; omega)

theorem mkChainMid_mem (anc : Nat → Nat) (lo hi : Nat) (b : Blk) (hb : b ∈ mkChainMid anc lo hi) :
    b.id = none ∧ lo ≤ b.level := by
  simp [mkChainMid, hdr] at hb
  obtain ⟨i, _, rfl⟩ := hb
  simp

theorem mkChain_mem (anc : Nat → Nat) (pt lo hi : Nat) (b : Blk) (hb : b ∈ mkChain anc pt lo hi) :
    b.id = none ∧ (lo ≤ b.level ∨ b.level = hi - 1) := by
  simp only [mkChain, List.mem_append, List.mem_singleton] at hb
  rcases hb with hb | rfl
  · exact ⟨(mkChainMid_mem anc lo hi b hb).1, Or.inl (mkChainMid_mem anc lo hi b hb).2⟩
  · exact ⟨rfl, Or.inr rfl⟩

/-- Nothing is lost: every block of the output before placement is still there. -/
theorem placeTheirs_keeps (anc : Nat → Nat) (pt : Nat) (pre rest : List Blk) (A x b : Blk)
    (hb : b ∈ pre ++ A :: rest) : b ∈ placeTheirs anc pt pre A rest x := by
  have e := splitDesc_append A.level rest
  unfold placeTheirs
  split
  · split
    · rw [← e] at hb; simp at hb ⊢; rcases hb with h | h | h | h <;> simp [h]
    · rw [← e] at hb; simp at hb ⊢; rcases hb with h | h | h | h <;> simp [h]
  · simp at hb ⊢; rcases hb with h | h | h <;> simp [h]

/-- Nothing is invented but `x` and created headings, which carry no `:ID:`. -/
theorem placeTheirs_new (anc : Nat → Nat) (pt : Nat) (pre rest : List Blk) (A x b : Blk)
    (hb : b ∈ placeTheirs anc pt pre A rest x) :
    b = x ∨ b ∈ pre ++ A :: rest ∨ b.id = none := by
  have e := splitDesc_append A.level rest
  unfold placeTheirs at hb
  split at hb
  · split at hb
    · rw [← e]; simp at hb ⊢; rcases hb with h | h | h | h | h <;> simp [h]
    · rw [← e]
      simp only [List.mem_append, List.mem_cons] at hb
      rcases hb with h | h | h | h | h | h
      · simp [h]
      · simp [h]
      · simp [h]
      · exact Or.inr (Or.inr (mkChain_mem _ _ _ _ b h).1)
      · simp [h]
      · simp [h]
  · rcases List.mem_append.mp hb with h | h
    · exact Or.inr (Or.inl h)
    · rcases List.mem_append.mp h with h | h
      · exact Or.inr (Or.inr (mkChain_mem _ _ _ _ b h).1)
      · exact Or.inl (List.mem_singleton.mp h)

theorem parentOf_skipList (A M B : List Blk) (y : Blk)
    (h : (∀ m ∈ M, y.level ≤ m.level) ∨ ∃ z ∈ B, z.level < y.level) :
    parentOf (A ++ M ++ B) y = parentOf (A ++ B) y := by
  unfold parentOf
  simp only [List.reverse_append, List.append_assoc, List.find?_append]
  cases hB : B.reverse.find? (fun b => decide (b.level < y.level)) with
  | some w => simp
  | none =>
    rw [List.find?_eq_none] at hB
    rcases h with h | ⟨z, hz, hzy⟩
    · have hM : M.reverse.find? (fun b => decide (b.level < y.level)) = none := by
        rw [List.find?_eq_none]
        intro m hm
        have := h m (List.mem_reverse.mp hm)
        simp; omega
      simp [hM]
    · exact absurd (by simpa using hzy) (hB z (List.mem_reverse.mpr hz))

/-- In the create-heading branch, the created headings and `x` change no later
block's parent: they all sit deeper than the anchor, and the block after the
anchor's subtree is at most as deep as the anchor. -/
theorem placeTheirs_keeps_later_parents (anc : Nat → Nat) (pt : Nat)
    (rest post1 post2 : List Blk) (A x y : Blk)
    (hl : A.level < x.level)
    (hd : ¬ (splitDesc A.level rest).1.all (fun b => decide (x.level ≤ b.level)) = true)
    (hpost : (splitDesc A.level rest).2 = post1 ++ y :: post2) :
    parentOf ((splitDesc A.level rest).1 ++ (mkChain anc pt (A.level + 1) x.level ++ x :: post1)) y =
    parentOf ((splitDesc A.level rest).1 ++ post1) y := by
  -- `x` is at least two levels below the anchor, else nothing could be in the way.
  have h2 : A.level + 2 ≤ x.level := by
    refine Classical.byContradiction fun hn => hd ?_
    apply List.all_eq_true.mpr
    intro b hb
    have := splitDesc_deep A.level rest b hb
    simp; omega
  have hM : ∀ m ∈ mkChain anc pt (A.level + 1) x.level ++ [x], A.level < m.level := by
    intro m hm
    rcases List.mem_append.mp hm with hm | hm
    · rcases (mkChain_mem anc pt _ _ m hm).2 with h | h <;> omega
    · rw [List.mem_singleton.mp hm]; exact hl
  have e : (splitDesc A.level rest).1 ++ (mkChain anc pt (A.level + 1) x.level ++ x :: post1) =
      (splitDesc A.level rest).1 ++ (mkChain anc pt (A.level + 1) x.level ++ [x]) ++ post1 := by
    simp
  rw [e]
  apply parentOf_skipList
  cases post1 with
  | nil =>
    have := splitDesc_rest_head A.level rest y post2 (by simpa using hpost)
    left; intro m hm; have := hM m hm; omega
  | cons z zs =>
    have hz := splitDesc_rest_head A.level rest z (zs ++ y :: post2) (by simpa using hpost)
    by_cases hy : y.level ≤ A.level
    · left; intro m hm; have := hM m hm; omega
    · right; exact ⟨z, by simp, by omega⟩

/-! ### 2a''. Decision Q14: a parentless theirs-only block deeper than level 1

Theirs' file opens with `** x` (no heading shallower before it). Before Q14 it
went to end of file and read as a child of the last shallower heading there,
an unrelated one (`old_orphan_under_last`). Now `place` creates heading(s)
with one neutral text `N` (`UNFILED`, made unique against every heading of
both sides, no state keyword, no `:ID:`): a fresh chain `1 .. x-1` at end of
file, or, once a created root exists, the placement of a theirs-only child
under it (`placeTheirs` with `N` for every text). When the output has no
heading shallower than `x`, end of file gives it no parent, as in theirs, and
nothing is created. Proved: the parent, if any, carries `N`
(`placeOrphan_parent_neutral`), hence is never a heading of either side
(`placeOrphan_never_existing`), and nothing is lost (`placeOrphan_keeps`). -/

/-- Pre-Q14: a parentless block is appended at end of file. -/
def oldOrphan (out : List Blk) (x : Blk) : List Blk := out ++ [x]

/-- The counterexample: ours `* Q`, theirs `** x`; `x` lands under `Q`. -/
theorem old_orphan_under_last :
    let Q : Blk := ⟨1, none, 5⟩
    let x : Blk := ⟨2, some 1, 9⟩
    oldOrphan [Q] x = [Q, x] ∧ parentOf [Q] x = some Q := by
  decide

/-- Mirrors the `parent is None` branch of `place`. `root` is the output split
around the created stand-in (the level-1 root, or the created heading at
level `x-1`) once one exists; every created heading has text `N`. -/
def placeOrphan (N : Nat) (out : List Blk) (root : Option (List Blk × Blk × List Blk))
    (x : Blk) : List Blk :=
  if x.level ≤ 1 then out ++ [x] else
  match root with
  | some (pre, R, rest) => placeTheirs (fun _ => N) N pre R rest x
  | none =>
    if out.all (fun b => decide (x.level ≤ b.level)) then out ++ [x]
    else out ++ (mkChain (fun _ => N) N 1 x.level ++ [x])

theorem parentOf_none_of_all_deep (out : List Blk) (x : Blk)
    (h : out.all (fun b => decide (x.level ≤ b.level)) = true) : parentOf out x = none := by
  unfold parentOf
  rw [List.find?_eq_none]
  intro b hb
  have := List.all_eq_true.mp h b (List.mem_reverse.mp hb)
  simp at this ⊢; omega

/-- **Decision Q14.** A parentless theirs-only block deeper than level 1 has,
after placement, either no parent (as in theirs) or a created heading with
the neutral text `N` as its parent. -/
theorem placeOrphan_parent_neutral (N : Nat) (out : List Blk)
    (root : Option (List Blk × Blk × List Blk)) (x : Blk) (hx : 1 < x.level)
    (hR : ∀ pre R rest, root = some (pre, R, rest) → R.body = N) :
    ∃ B C, placeOrphan N out root x = B ++ x :: C ∧
      ∀ h, parentOf B x = some h → h.body = N := by
  have h1 : ¬ x.level ≤ 1 := by omega
  cases root with
  | some t =>
    obtain ⟨pre, R, rest⟩ := t
    obtain ⟨B, C, h, he, hp, hb⟩ :=
      placeTheirs_parent_text (fun _ => N) N pre rest R x (hR pre R rest rfl) (by omega)
    refine ⟨B, C, by simp [placeOrphan, h1, he], ?_⟩
    intro h' hh'
    rw [hp] at hh'
    cases hh'
    exact hb
  | none =>
    by_cases hd : out.all (fun b => decide (x.level ≤ b.level)) = true
    · refine ⟨out, [], by simp [placeOrphan, h1, hd], ?_⟩
      intro h hh
      rw [parentOf_none_of_all_deep out x hd] at hh
      cases hh
    · refine ⟨out ++ mkChainMid (fun _ => N) 1 x.level ++ [hdr (x.level - 1) N], [], ?_, ?_⟩
      · simp [placeOrphan, h1, hd, mkChain]
      · intro h hh
        rw [parentOf_snoc _ _ _ (by simp [hdr]; omega)] at hh
        cases hh
        rfl

/-- Hence never under a heading of either side, when `N` is fresh for them
(`_unfiled` picks the first `UNFILED (n)` no heading uses). -/
theorem placeOrphan_never_existing (N : Nat) (out orig : List Blk)
    (root : Option (List Blk × Blk × List Blk)) (x : Blk) (hx : 1 < x.level)
    (hR : ∀ pre R rest, root = some (pre, R, rest) → R.body = N)
    (hfresh : ∀ b ∈ orig, b.body ≠ N) :
    ∃ B C, placeOrphan N out root x = B ++ x :: C ∧
      ∀ h, parentOf B x = some h → h ∉ orig := by
  obtain ⟨B, C, he, hp⟩ := placeOrphan_parent_neutral N out root x hx hR
  exact ⟨B, C, he, fun h hh hm => hfresh h hm (hp h hh)⟩

/-- Nothing is lost: every block of the output is still there. -/
theorem placeOrphan_keeps (N : Nat) (out : List Blk) (x b : Blk)
    (root : Option (List Blk × Blk × List Blk))
    (hroot : ∀ pre' R' rest', root = some (pre', R', rest') → out = pre' ++ R' :: rest')
    (hb : b ∈ out) : b ∈ placeOrphan N out root x := by
  unfold placeOrphan
  split
  · simp [hb]
  · cases root with
    | some t =>
      obtain ⟨pre', R', rest'⟩ := t
      rw [hroot pre' R' rest' rfl] at hb
      exact placeTheirs_keeps _ _ _ _ _ _ _ hb
    | none =>
      simp only
      split <;> simp [hb]

/-! ### 2b. Loss: unidentified blocks (no `:ID:`) -/

/-- Pre-fix: theirs' unidentified block is kept only if it is not a SUBSTRING
of ours. A block is `(level, text)`; `"** T"` is a substring of `"*** T"`, so
`substr b c` holds when the text agrees and `b` has no more stars. -/
def substr (b c : Nat × Nat) : Bool := b.2 == c.2 && decide (b.1 ≤ c.1)

def oldUnid (ours theirs : List (Nat × Nat)) : List (Nat × Nat) :=
  ours ++ theirs.filter (fun b => !(ours.any (substr b)))

theorem old_union_drops_substring_block :
    (2, 7) ∈ [((2 : Nat), (7 : Nat))] ∧ (2, 7) ∉ oldUnid [(3, 7)] [(2, 7)] := by decide

/-- Post-fix: a multiset match; each ours block can stand for one theirs block. -/
def unidExtra {β : Type} [DecidableEq β] : List β → List β → List β
  | _, [] => []
  | pool, b :: bs => if b ∈ pool then unidExtra (pool.erase b) bs else b :: unidExtra pool bs

theorem unidExtra_count {β : Type} [DecidableEq β] (pool theirs : List β) (b : β) :
    theirs.count b ≤ pool.count b + (unidExtra pool theirs).count b := by
  induction theirs generalizing pool with
  | nil => simp
  | cons x xs ih =>
    simp only [unidExtra]
    split
    · rename_i hx
      have := ih (pool.erase x)
      by_cases hb : x = b
      · subst hb
        have hpos := List.count_pos_iff.mpr hx
        rw [List.count_erase_self] at this
        simp [List.count_cons]; omega
      · rw [List.count_erase_of_ne (Ne.symm hb)] at this
        simp [List.count_cons, hb]; omega
    · have := ih pool
      by_cases hb : x = b
      · subst hb; simp [List.count_cons]; omega
      · simp [List.count_cons, hb]; omega

/-- The merged unidentified blocks hold every block of EITHER side at least as
often as that side does. -/
theorem unid_union_loses_nothing {β : Type} [DecidableEq β] (ours theirs : List β) (b : β) :
    ours.count b ≤ (ours ++ unidExtra ours theirs).count b ∧
    theirs.count b ≤ (ours ++ unidExtra ours theirs).count b := by
  have := unidExtra_count ours theirs b
  simp [List.count_append]; omega

end DatacoreSpec.OrgTools
