---------------------------- MODULE Delivery ----------------------------
(* Rev 3 unified Delivery model: sys.deliver for turn & mid-turn hook,
   tick-re-evaluated WAIT in sees, monotone per-seat ordinals, and
   RefusalIsolation (refuse depends only on visible(seat, tick)). *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS N, MaxTick

VARIABLES
    tick,       \* kernel logical tick (sys.tick)
    facts,      \* sequence of appended facts: [tick, mode \in {"immediate", "wait", "hidden"}]
    held,       \* facts currently returning WAIT (re-evaluated strictly on sys.tick)
    scheduled,  \* set of <<deliver_tick, seq>> pairs in seat's inbox heap
    shown,      \* sequence of delivered seqs (index = per-seat 1-based ordinal)
    delivered   \* delivery count per seq

vars == <<tick, facts, held, scheduled, shown, delivered>>
Idx == 1..N

VisibleSeqs == {p[2] : p \in {q \in scheduled : q[1] <= tick}} \cup {shown[i] : i \in 1..Len(shown)}

Init ==
    /\ tick = 0
    /\ facts = <<>>
    /\ held = {}
    /\ scheduled = {}
    /\ shown = <<>>
    /\ delivered = [i \in Idx |-> 0]

AppendFact ==
    /\ Len(facts) < N
    /\ \E mode \in {"immediate", "wait", "hidden"} :
        LET s == Len(facts) + 1 IN
        /\ facts' = Append(facts, [t |-> tick, mode |-> mode])
        /\ held' = IF mode = "wait" THEN held \cup {s} ELSE held
        /\ scheduled' = IF mode = "immediate" THEN scheduled \cup {<<tick, s>>} ELSE scheduled
    /\ UNCHANGED <<tick, shown, delivered>>

Tick ==
    /\ tick < MaxTick
    /\ tick' = tick + 1
    /\ \E release \in SUBSET held :
        /\ held' = held \ release
        /\ scheduled' = scheduled \cup {<<tick + 1, s>> : s \in release}
    /\ UNCHANGED <<facts, shown, delivered>>

Deliver ==
    LET due == {p \in scheduled : p[1] <= tick} IN
    /\ due # {}
    /\ LET pick == CHOOSE p \in due : \A q \in due : (p[1] < q[1]) \/ (p[1] = q[1] /\ p[2] <= q[2])
           s == pick[2] IN
        /\ scheduled' = scheduled \ {pick}
        /\ shown' = Append(shown, s)
        /\ delivered' = [delivered EXCEPT ![s] = @ + 1]
    /\ UNCHANGED <<tick, facts, held>>

Next == AppendFact \/ Tick \/ Deliver
Spec == Init /\ [][Next]_vars /\ WF_vars(Deliver) /\ WF_vars(Tick)

NoEarlyDelivery ==
    \A i \in 1..Len(shown) : facts[shown[i]].t <= tick

DeliveredAtMostOnce ==
    \A i \in Idx : delivered[i] <= 1

MonotoneOrdinals ==
    \A i, j \in 1..Len(shown) : (i # j) => (shown[i] # shown[j])

RefusalIsolation ==
    \A s \in VisibleSeqs : facts[s].mode # "hidden" /\ ~(s \in held)

EventualDelivery ==
    \A p \in scheduled : <>(delivered[p[2]] = 1)
=============================================================================
