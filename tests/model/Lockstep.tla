---------------------------- MODULE Lockstep ----------------------------
(* Rev 3 BSP Lockstep driver: non-blocking submit, active/waiting/restarting seat
   states, paused turn retry without burning ticks, deterministic verdict flush
   at tick boundary, and strict quiescent exit (only when no future deliveries,
   WAIT entries, or emit hooks exist). *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Seats, MaxTick, HasEmit

VARIABLES
    tick,        \* logical tick
    seatState,   \* [Seats -> {"waiting", "active", "restarting"}]
    paused,      \* [Seats -> BOOLEAN]
    buffered,    \* subset of Seats with pending verdicts to flush at tick boundary
    hasFuture,   \* BOOLEAN: future heap (deliver_tick > tick) or WAIT entries exist
    ended        \* "none" | "ticks" | "quiescent"

vars == <<tick, seatState, paused, buffered, hasFuture, ended>>

AllWaiting == \A s \in Seats : seatState[s] = "waiting"

Init ==
    /\ tick = 0
    /\ seatState = [s \in Seats |-> "waiting"]
    /\ paused = [s \in Seats |-> FALSE]
    /\ buffered = {}
    /\ hasFuture = FALSE
    /\ ended = "none"

StartTurn(s) ==
    /\ ended = "none"
    /\ seatState[s] = "waiting"
    /\ seatState' = [seatState EXCEPT ![s] = "active"]
    /\ UNCHANGED <<tick, paused, buffered, hasFuture, ended>>

Submit(s) ==
    /\ ended = "none"
    /\ seatState[s] = "active"
    /\ buffered' = buffered \cup {s}
    /\ UNCHANGED <<tick, seatState, paused, hasFuture, ended>>

ScheduleFuture(s) ==
    /\ ended = "none"
    /\ seatState[s] = "active"
    /\ hasFuture' = TRUE
    /\ UNCHANGED <<tick, seatState, paused, buffered, ended>>

PauseTurn(s) ==
    /\ ended = "none"
    /\ seatState[s] = "active"
    /\ ~paused[s]
    /\ paused' = [paused EXCEPT ![s] = TRUE]
    /\ UNCHANGED <<tick, seatState, buffered, hasFuture, ended>>

ResumeTurn(s) ==
    /\ ended = "none"
    /\ seatState[s] = "active"
    /\ paused[s]
    /\ paused' = [paused EXCEPT ![s] = FALSE]
    /\ UNCHANGED <<tick, seatState, buffered, hasFuture, ended>>

EndTurn(s) ==
    /\ ended = "none"
    /\ seatState[s] = "active"
    /\ ~paused[s]
    /\ seatState' = [seatState EXCEPT ![s] = "waiting"]
    /\ UNCHANGED <<tick, paused, buffered, hasFuture, ended>>

RestartSeat(s) ==
    /\ ended = "none"
    /\ seatState[s] = "waiting"
    /\ seatState' = [seatState EXCEPT ![s] = "restarting"]
    /\ UNCHANGED <<tick, paused, buffered, hasFuture, ended>>

CompleteRestart(s) ==
    /\ ended = "none"
    /\ seatState[s] = "restarting"
    /\ seatState' = [seatState EXCEPT ![s] = "waiting"]
    /\ UNCHANGED <<tick, paused, buffered, hasFuture, ended>>

AdvanceTick ==
    /\ ended = "none"
    /\ AllWaiting
    /\ buffered' = {}
    /\ IF ~hasFuture /\ ~HasEmit /\ tick > 0
       THEN /\ ended' = "quiescent"
            /\ UNCHANGED <<tick, seatState, paused, hasFuture>>
       ELSE IF tick >= MaxTick
       THEN /\ ended' = "ticks"
            /\ UNCHANGED <<tick, seatState, paused, hasFuture>>
       ELSE /\ tick' = tick + 1
            /\ hasFuture' \in {FALSE, hasFuture}
            /\ UNCHANGED <<seatState, paused, ended>>

Terminated ==
    /\ ended # "none"
    /\ UNCHANGED vars

Next ==
    \/ (\E s \in Seats : StartTurn(s) \/ Submit(s) \/ ScheduleFuture(s)
                         \/ PauseTurn(s) \/ ResumeTurn(s) \/ EndTurn(s)
                         \/ RestartSeat(s) \/ CompleteRestart(s))
    \/ AdvanceTick
    \/ Terminated

Spec == Init /\ [][Next]_vars /\ WF_vars(AdvanceTick)

NoPrematureQuiescence ==
    (ended = "quiescent") => (~hasFuture /\ ~HasEmit /\ AllWaiting)

NoVacuousTickBurn ==
    [][(\E s \in Seats : paused[s]) => (tick' = tick)]_vars

DeterministicVerdictOrder ==
    (ended # "none") => (buffered = {})
=============================================================================
