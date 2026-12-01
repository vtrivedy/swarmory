---------------------------- MODULE Lockstep ----------------------------
(* BSP Lockstep driver: non-blocking submit, active/waiting/restarting agent
   states, paused turn retry without burning ticks, deterministic verdict flush
   at tick boundary, and strict quiescent exit (only when no future deliveries,
   WAIT entries, or emit hooks exist). *)
EXTENDS Naturals, Sequences, FiniteSets

CONSTANTS Agents, MaxTick, HasEmit

VARIABLES
    tick,        \* logical tick
    agentState,  \* [Agents -> {"waiting", "active", "restarting"}]
    paused,      \* [Agents -> BOOLEAN]
    buffered,    \* subset of Agents with pending verdicts to flush at tick boundary
    hasFuture,   \* BOOLEAN: future heap (deliver_tick > tick) or WAIT entries exist
    ended        \* "none" | "ticks" | "quiescent"

vars == <<tick, agentState, paused, buffered, hasFuture, ended>>

AllWaiting == \A a \in Agents : agentState[a] = "waiting"

Init ==
    /\ tick = 0
    /\ agentState = [a \in Agents |-> "waiting"]
    /\ paused = [a \in Agents |-> FALSE]
    /\ buffered = {}
    /\ hasFuture = FALSE
    /\ ended = "none"

StartTurn(a) ==
    /\ ended = "none"
    /\ agentState[a] = "waiting"
    /\ agentState' = [agentState EXCEPT ![a] = "active"]
    /\ UNCHANGED <<tick, paused, buffered, hasFuture, ended>>

Submit(a) ==
    /\ ended = "none"
    /\ agentState[a] = "active"
    /\ buffered' = buffered \cup {a}
    /\ UNCHANGED <<tick, agentState, paused, hasFuture, ended>>

ScheduleFuture(a) ==
    /\ ended = "none"
    /\ agentState[a] = "active"
    /\ hasFuture' = TRUE
    /\ UNCHANGED <<tick, agentState, paused, buffered, ended>>

PauseTurn(a) ==
    /\ ended = "none"
    /\ agentState[a] = "active"
    /\ ~paused[a]
    /\ paused' = [paused EXCEPT ![a] = TRUE]
    /\ UNCHANGED <<tick, agentState, buffered, hasFuture, ended>>

ResumeTurn(a) ==
    /\ ended = "none"
    /\ agentState[a] = "active"
    /\ paused[a]
    /\ paused' = [paused EXCEPT ![a] = FALSE]
    /\ UNCHANGED <<tick, agentState, buffered, hasFuture, ended>>

EndTurn(a) ==
    /\ ended = "none"
    /\ agentState[a] = "active"
    /\ ~paused[a]
    /\ agentState' = [agentState EXCEPT ![a] = "waiting"]
    /\ UNCHANGED <<tick, paused, buffered, hasFuture, ended>>

RestartAgent(a) ==
    /\ ended = "none"
    /\ agentState[a] = "waiting"
    /\ agentState' = [agentState EXCEPT ![a] = "restarting"]
    /\ UNCHANGED <<tick, paused, buffered, hasFuture, ended>>

CompleteRestart(a) ==
    /\ ended = "none"
    /\ agentState[a] = "restarting"
    /\ agentState' = [agentState EXCEPT ![a] = "waiting"]
    /\ UNCHANGED <<tick, paused, buffered, hasFuture, ended>>

AdvanceTick ==
    /\ ended = "none"
    /\ AllWaiting
    /\ buffered' = {}
    /\ IF ~hasFuture /\ ~HasEmit /\ tick > 0
       THEN /\ ended' = "quiescent"
            /\ UNCHANGED <<tick, agentState, paused, hasFuture>>
       ELSE IF tick >= MaxTick
       THEN /\ ended' = "ticks"
            /\ UNCHANGED <<tick, agentState, paused, hasFuture>>
       ELSE /\ tick' = tick + 1
            /\ hasFuture' \in {FALSE, hasFuture}
            /\ UNCHANGED <<agentState, paused, ended>>

Terminated ==
    /\ ended # "none"
    /\ UNCHANGED vars

Next ==
    \/ (\E a \in Agents : StartTurn(a) \/ Submit(a) \/ ScheduleFuture(a)
                          \/ PauseTurn(a) \/ ResumeTurn(a) \/ EndTurn(a)
                          \/ RestartAgent(a) \/ CompleteRestart(a))
    \/ AdvanceTick
    \/ Terminated

Spec == Init /\ [][Next]_vars /\ WF_vars(AdvanceTick)

NoPrematureQuiescence ==
    (ended = "quiescent") => (~hasFuture /\ ~HasEmit /\ AllWaiting)

NoVacuousTickBurn ==
    [][(\E a \in Agents : paused[a]) => (tick' = tick)]_vars

DeterministicVerdictOrder ==
    (ended # "none") => (buffered = {})
=============================================================================
