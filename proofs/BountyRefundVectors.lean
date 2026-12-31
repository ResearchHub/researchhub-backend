import BountyRefund

/-!
Prints refund splits computed by the proven model, as JSON. The backend tests
check that the Python code gives the same results. See `README.md`.
-/

open BountyRefund

/-- 1 RSC in units of 1e-10 RSC. -/
def rsc : Nat := 10 ^ 10

structure Case where
  remaining : Nat
  contributions : List Entry

def chosen : List Case := [
  ⟨100 * rsc, [(1, 100 * rsc)]⟩,
  ⟨150 * rsc, [(1, 100 * rsc), (2, 50 * rsc)]⟩,
  -- One user funding twice, alone and with someone else in between.
  ⟨150 * rsc, [(1, 100 * rsc), (1, 50 * rsc)]⟩,
  ⟨90 * rsc, [(1, 100 * rsc), (2, 30 * rsc), (1, 50 * rsc)]⟩,
  -- Shares that do not divide evenly.
  ⟨3 * rsc, [(1, rsc), (2, rsc), (3, rsc)]⟩,
  ⟨rsc, [(1, rsc), (2, rsc), (3, rsc)]⟩,
  ⟨1, [(1, 1), (2, 1)]⟩,
  -- The escrow is empty, holds more than was put in, or nothing was put in.
  ⟨0, [(1, 100 * rsc), (2, 50 * rsc)]⟩,
  ⟨200 * rsc, [(1, 100 * rsc), (2, 50 * rsc)]⟩,
  ⟨rsc, [(1, 0), (2, 0)]⟩,
  -- The largest amount the database columns hold.
  ⟨10 ^ 19 - 1, [(1, 10 ^ 19 - 1), (2, 10 ^ 19 - 1), (3, 1)]⟩
]

def random (gen : StdGen) : Case × StdGen := Id.run do
  let mut gen := gen
  let mut contributions := []
  let (count, g) := randNat gen 1 6
  gen := g
  for _ in [0:count] do
    let (funder, g) := randNat gen 1 4
    let (amount, g) := randNat g 1 (1000 * rsc)
    gen := g
    contributions := (funder, amount) :: contributions
  let (remaining, g) := randNat gen 0 (total contributions)
  return (⟨remaining, contributions⟩, g)

def randoms (count seed : Nat) : List Case := Id.run do
  let mut gen := mkStdGen seed
  let mut cases := []
  for _ in [0:count] do
    let (case, g) := random gen
    gen := g
    cases := case :: cases
  return cases

def jsonList (items : List String) : String :=
  "[" ++ ", ".intercalate items ++ "]"

def Case.json (c : Case) : String :=
  let entries (es : List Entry) := jsonList (es.map fun e => s!"[{e.1}, {e.2}]")
  s!"  \{\"remaining\": {c.remaining}, \"contributions\": {entries c.contributions}, " ++
  s!"\"refunds\": {entries (split c.remaining c.contributions)}}"

def main : IO Unit := do
  IO.println "["
  IO.println (",\n".intercalate ((chosen ++ randoms 200 1).map Case.json))
  IO.println "]"
