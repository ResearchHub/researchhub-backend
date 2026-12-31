/-!
# Splitting what is left of a bounty between its funders

A model of `split_refund_units` in
`src/reputation/services/bounty_refund_service.py`. Amounts are whole units of
1e-10 RSC, the precision of `Escrow.amount_holding`, so they are natural
numbers and division rounds down.
-/

namespace BountyRefund

/-- A funder's id and an amount: what they put in, or what they get back. -/
abbrev Entry := Nat × Nat

def total (entries : List Entry) : Nat :=
  (entries.map (·.2)).sum

/-- Everything `funder` put in, over all of their contributions. -/
def contributed (funder : Nat) (entries : List Entry) : Nat :=
  total (entries.filter (·.1 = funder))

/-- Add an amount to a funder's entry, or append one if they have none. -/
def credit (funder amount : Nat) : List Entry → List Entry
  | [] => [(funder, amount)]
  | (f, a) :: rest =>
    if f = funder then (f, a + amount) :: rest
    else (f, a) :: credit funder amount rest

/-- One entry per funder, in the order they first contributed. -/
def merge (contributions : List Entry) : List Entry :=
  contributions.foldl (fun merged c => credit c.1 c.2 merged) []

/-- Each funder's part of `remaining`, in proportion to what they put in. -/
def split (remaining : Nat) (contributions : List Entry) : List Entry :=
  let funders := merge contributions
  let paidIn := total funders
  let pool := min remaining paidIn
  funders.map fun (funder, amount) => (funder, pool * amount / paidIn)

/-! ## Merging a funder's contributions -/

@[simp] theorem total_nil : total [] = 0 := rfl

@[simp] theorem total_cons (e : Entry) (es : List Entry) :
    total (e :: es) = e.2 + total es := by
  simp [total]

theorem contributed_cons (f : Nat) (e : Entry) (es : List Entry) :
    contributed f (e :: es) = (if e.1 = f then e.2 else 0) + contributed f es := by
  by_cases h : e.1 = f <;> simp [contributed, h]

theorem total_credit (f a : Nat) (es : List Entry) :
    total (credit f a es) = total es + a := by
  induction es with
  | nil => simp [credit]
  | cons e es ih =>
    by_cases h : e.1 = f <;> simp [credit, h, ih] <;> omega

theorem contributed_credit (f g a : Nat) (es : List Entry) :
    contributed f (credit g a es) = contributed f es + if g = f then a else 0 := by
  induction es with
  | nil => by_cases h : g = f <;> simp [credit, contributed, h]
  | cons e es ih =>
    by_cases h : e.1 = g
    · subst h
      by_cases h' : e.1 = f <;> simp [credit, contributed_cons, h'] <;> omega
    · simp only [credit, h, ite_false, contributed_cons, ih]
      omega

theorem mem_funders_credit (f g a : Nat) (es : List Entry) :
    f ∈ (credit g a es).map (·.1) ↔ f = g ∨ f ∈ es.map (·.1) := by
  induction es with
  | nil => simp [credit]
  | cons e es ih =>
    by_cases h : e.1 = g
    · subst h
      simp [credit]
    · simp only [credit, h, ite_false, List.map_cons, List.mem_cons, ih]
      constructor <;> (rintro (h | h | h) <;> simp [h])

theorem nodup_credit (g a : Nat) (es : List Entry) (h : (es.map (·.1)).Nodup) :
    ((credit g a es).map (·.1)).Nodup := by
  induction es with
  | nil => simp [credit]
  | cons e es ih =>
    rw [List.map_cons, List.nodup_cons] at h
    by_cases he : e.1 = g
    · simpa only [credit, he, ite_true, List.map_cons, List.nodup_cons] using he ▸ h
    · simp only [credit, he, ite_false, List.map_cons, List.nodup_cons]
      refine ⟨?_, ih h.2⟩
      rw [mem_funders_credit]
      rintro (h' | h')
      · exact he h'
      · exact h.1 h'

private theorem foldl_credit (cs acc : List Entry) :
    let merged := cs.foldl (fun merged c => credit c.1 c.2 merged) acc
    total merged = total acc + total cs ∧
    (∀ f, contributed f merged = contributed f acc + contributed f cs) ∧
    (∀ f, f ∈ merged.map (·.1) ↔ f ∈ acc.map (·.1) ∨ f ∈ cs.map (·.1)) ∧
    ((acc.map (·.1)).Nodup → (merged.map (·.1)).Nodup) := by
  induction cs generalizing acc with
  | nil => simp [contributed]
  | cons c cs ih =>
    obtain ⟨h1, h2, h3, h4⟩ := ih (credit c.1 c.2 acc)
    refine ⟨?_, fun f => ?_, fun f => ?_, fun h => h4 (nodup_credit _ _ _ h)⟩
    · simp only [List.foldl_cons, h1, total_credit, total_cons]; omega
    · simp only [List.foldl_cons, h2, contributed_credit, contributed_cons]; omega
    · simp only [List.foldl_cons, h3, mem_funders_credit, List.map_cons, List.mem_cons]
      rw [or_assoc, or_left_comm]

theorem total_merge (cs : List Entry) : total (merge cs) = total cs :=
  (foldl_credit cs []).1.trans (Nat.zero_add _)

theorem contributed_merge (f : Nat) (cs : List Entry) :
    contributed f (merge cs) = contributed f cs :=
  ((foldl_credit cs []).2.1 f).trans (Nat.zero_add _)

theorem mem_funders_merge (f : Nat) (cs : List Entry) :
    f ∈ (merge cs).map (·.1) ↔ f ∈ cs.map (·.1) :=
  ((foldl_credit cs []).2.2.1 f).trans (by simp)

theorem nodup_merge (cs : List Entry) : ((merge cs).map (·.1)).Nodup :=
  (foldl_credit cs []).2.2.2 (by simp)

theorem contributed_eq_zero (f : Nat) (es : List Entry) (h : f ∉ es.map (·.1)) :
    contributed f es = 0 := by
  induction es with
  | nil => rfl
  | cons e es ih =>
    simp only [List.map_cons, List.mem_cons, not_or] at h
    simp [contributed_cons, Ne.symm h.1, ih h.2]

theorem contributed_of_mem (e : Entry) (es : List Entry)
    (hn : (es.map (·.1)).Nodup) (h : e ∈ es) : contributed e.1 es = e.2 := by
  induction es with
  | nil => simp at h
  | cons d es ih =>
    rw [List.map_cons, List.nodup_cons] at hn
    rcases List.mem_cons.1 h with rfl | h
    · simp [contributed_cons, contributed_eq_zero _ _ hn.1]
    · have : d.1 ≠ e.1 := fun hd => hn.1 (hd ▸ List.mem_map_of_mem h)
      simp [contributed_cons, this, ih hn.2 h]

/-- After merging, a funder's entry holds everything they put in. -/
theorem merged_amount (e : Entry) (cs : List Entry) (h : e ∈ merge cs) :
    e.2 = contributed e.1 cs := by
  rw [← contributed_merge, contributed_of_mem e _ (nodup_merge cs) h]

/-! ## Rounding -/

private theorem total_shares_mul_le (pool paidIn : Nat) (es : List Entry) :
    total (es.map fun e => (e.1, pool * e.2 / paidIn)) * paidIn ≤ pool * total es := by
  induction es with
  | nil => simp
  | cons e es ih =>
    have := Nat.div_mul_le_self (pool * e.2) paidIn
    simp only [List.map_cons, total_cons, Nat.add_mul, Nat.mul_add]
    omega

private theorem mul_total_le_shares (pool paidIn : Nat) (hp : 0 < paidIn)
    (es : List Entry) :
    pool * total es + es.length ≤
      total (es.map fun e => (e.1, pool * e.2 / paidIn)) * paidIn
        + es.length * paidIn := by
  induction es with
  | nil => simp
  | cons e es ih =>
    have := Nat.lt_div_mul_add (a := pool * e.2) hp
    simp only [List.map_cons, total_cons, List.length_cons, Nat.add_mul, Nat.mul_add,
      Nat.one_mul]
    omega

/-! ## What the split guarantees -/

/-- Every funder is in the split, and nobody else is. -/
theorem funders_split (remaining f : Nat) (cs : List Entry) :
    f ∈ (split remaining cs).map (·.1) ↔ f ∈ cs.map (·.1) := by
  rw [← mem_funders_merge f cs]
  simp [split]

/-- Nobody is refunded twice. -/
theorem nodup_split (remaining : Nat) (cs : List Entry) :
    ((split remaining cs).map (·.1)).Nodup := by
  simpa [split, List.map_map, Function.comp_def] using nodup_merge cs

/-- Refunds never add up to more than the escrow holds. -/
theorem total_split_le (remaining : Nat) (cs : List Entry) :
    total (split remaining cs) ≤ remaining := by
  have h := total_shares_mul_le (min remaining (total (merge cs))) (total (merge cs))
    (merge cs)
  rcases Nat.eq_zero_or_pos (total (merge cs)) with h0 | hp
  · have : ∀ es : List Entry, total (es.map fun e => (e.1, 0)) = 0 := by
      intro es; induction es <;> simp_all
    simp [split, h0, this]
  · exact Nat.le_trans (Nat.le_of_mul_le_mul_right h hp) (Nat.min_le_left _ _)

/-- Nobody gets back more than they put in. -/
theorem refund_le_contributed (remaining : Nat) (cs : List Entry) (r : Entry)
    (h : r ∈ split remaining cs) : r.2 ≤ contributed r.1 cs := by
  obtain ⟨e, he, rfl⟩ := List.mem_map.1 h
  rw [← merged_amount e cs he]
  apply Nat.div_le_of_le_mul
  exact Nat.mul_le_mul_right _ (Nat.min_le_right _ _)

/-- If nothing was paid out, everyone gets back exactly what they put in. -/
theorem full_refund (remaining : Nat) (cs : List Entry) (hr : total cs ≤ remaining)
    (r : Entry) (h : r ∈ split remaining cs) : r.2 = contributed r.1 cs := by
  obtain ⟨e, he, rfl⟩ := List.mem_map.1 h
  rw [← merged_amount e cs he]
  rw [← total_merge] at hr
  simp only [Nat.min_eq_right hr]
  rcases Nat.eq_zero_or_pos (total (merge cs)) with h0 | hp
  · have : ∀ es : List Entry, e ∈ es → e.2 ≤ total es := by
      intro es hm
      induction es with
      | nil => simp at hm
      | cons d es ih =>
        rcases List.mem_cons.1 hm with rfl | hm
        · simp
        · have := ih hm; simp; omega
    have := this _ he
    simp [h0]; omega
  · exact Nat.mul_div_cancel_left _ hp

/-- Rounding leaves less than one unit per funder behind. -/
theorem rounding_loss (remaining : Nat) (cs : List Entry) (hc : cs ≠ []) :
    min remaining (total cs) < total (split remaining cs) + (split remaining cs).length := by
  have hlen : 0 < (merge cs).length := by
    obtain ⟨c, hm⟩ := List.exists_mem_of_ne_nil cs hc
    have := (mem_funders_merge c.1 cs).2 (List.mem_map_of_mem hm)
    simpa using List.length_pos_of_mem this
  have hs : (split remaining cs).length = (merge cs).length := by simp [split]
  rw [hs, ← total_merge]
  rcases Nat.eq_zero_or_pos (total (merge cs)) with h0 | hp
  · rw [h0]; simp; omega
  · have h := mul_total_le_shares (min remaining (total (merge cs))) _ hp (merge cs)
    apply Nat.lt_of_mul_lt_mul_right (a := total (merge cs))
    rw [Nat.add_mul]
    exact Nat.lt_of_lt_of_le (Nat.lt_add_of_pos_right hlen) h

/-! The build fails if a proof is unfinished or uses more than Lean's own axioms. -/

/-- info: 'BountyRefund.funders_split' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms funders_split

/-- info: 'BountyRefund.nodup_split' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms nodup_split

/-- info: 'BountyRefund.total_split_le' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms total_split_le

/-- info: 'BountyRefund.refund_le_contributed' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms refund_le_contributed

/-- info: 'BountyRefund.full_refund' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms full_refund

/-- info: 'BountyRefund.rounding_loss' depends on axioms: [propext, Classical.choice, Quot.sound] -/
#guard_msgs in #print axioms rounding_loss

end BountyRefund
