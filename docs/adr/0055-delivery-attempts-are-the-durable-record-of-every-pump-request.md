# Delivery Attempts Are the Durable Record of Every Pump Request

**Status:** Accepted — partly implemented. #787 records every irrigation attempt from confirm-ON, when it is charged, to its close as `completed` or `aborted`, and derives Dispensed Volume from them in the per-growspace store of item 5, retention, row limit and fail-closed read included. #882 makes every scheduled, steering and manual request that reaches the gate an attempt: refused ones closed `suppressed` and merged into runs, the write before the ON command, and the trigger evidence of item 6. A request whose pump never confirms ON closes `not_delivered`, or `aborted` when something stopped it first, uncharged. #883 makes drains attempts too, with their slot as evidence and never charged, and records a `not_delivered` attempt's window from the ON command to OFF read back. #884 is item 9: an attempt left open closes `interrupted` at the next start, and its pump reading ON is switched off as ours. Its end is the earlier of its planned end and the moment it was found, and a request that never confirmed ON ends at its last recorded moment. A pump not reporting at start keeps its attempt open until it reads ON or OFF, so a smart plug that joins late is still recognised. #903 is item 8: a shot closed `completed` or `aborted` whose supply or zone has a flow meter carries `metered_l`, the meter entity, its kind and unit, or why it read nothing usable, and its charge rises to `max(charged_l, metered_l)`. Item 8's open questions (configuration, tolerance, and `metered_l` in Aggregate Water Use) are decided by [ADR-0064](0064-flow-meters-are-evidence-and-a-flow-rate-is-only-ever-proposed.md).

Nothing recorded one pump request from start to end (#549). [[Reliability Evidence]] counts requested, fired and completed cycles but keeps no individual cycle. The [[Safety Ledger]] keeps events, but only transitions, faults and not-delivered cycles, in one 500-row ring shared by every growspace. The [[In-flight Marker]] notes only that a pump is running. So "what happened to the 14:30 shot", and "why was I capped", had no answer, and a restart could not tell our own interrupted shot from a person at the pump.

Every request that reaches the [[Pump Cycle Gate]] now becomes one **[[Delivery Attempt]]**, and those attempts are the source of [[Dispensed Volume]].

1. **Scope.** Scheduled, steering, manual and drain requests all get an attempt, including the ones the gate or an operator hold refuses: a suppressed request is half the requested-vs-delivered story. A steering tick that withholds a shot never asks, so it makes no attempt; recording those would mean one row a minute.
2. **Lifecycle.** An attempt moves **Requested → Actuated → Closed**. It is actuated when the pump confirms ON. It closes with an outcome of `suppressed` (with the reason), `not_delivered` (an [[Unconfirmed Pump Cycle]]), `completed`, `aborted` (with the cause) or `interrupted`, and a separate flag for whether OFF was read back. Its delivered-volume evidence is `estimated` (measured ON time × flow rate) or `metered`, and only a metered attempt can be **short** or **over**. "Verified" is not a state, because `completed_verified` in Reliability Evidence already means OFF was read back, and those documented counter keys stay as they are.
3. **Actuator confirmation** is what already ships, unchanged: the event-driven ON wait (10 s), the [[Pump Readback]] of OFF (1 s to 6 s), and their fault latches, all through ADR-0022's driver. The attempt records the four moments (ON commanded, ON read, OFF commanded, OFF read). It adds no gate and changes no timing, so actuator confirmation is a complete answer for the majority who will never fit a flow meter.
4. **When it is written to disk.** The attempt is written through **before the ON command**, once the gate has passed. It is written through again **at confirm-ON**, which charges it against Dispensed Volume (ADR-0054). Its close, and every suppressed attempt, go through a batched save like Reliability Evidence. The first write exists so that a crash between command and confirmation still leaves an open attempt behind. A lost close costs nothing: the next start finds the attempt open and closes it as `interrupted`.
5. **Storage and retention.** Each growspace gets its own store, `growspace_manager.deliveries_<entry>_<growspace>`, so a write rewrites one growspace's week and not everyone's.
   - Raw attempts are kept for **7 days**.
   - Consecutive suppressions with the same reason are **merged into one row**, with a count and first/last times.
   - A hard limit of 2,000 rows evicts the oldest rows _not dated today_. Today's charged rows are never evicted, because the cap is derived from them.
   - An unreadable store **holds that growspace's cycles**, reported the way `fault_record_unreadable` is.
   - Anything older than 7 days survives as the daily water sums, the Reliability Evidence counts, and whatever Grow Runs later project.
6. **What an attempt records.**
   - **Identity:** a stable `attempt_id`, `growspace_id` and `output`. The [[Irrigation Zone]] is recorded too (ADR-0057).
   - **Trigger and its evidence:** for `schedule`, the slot; for `steering`, the phase, the triggering VWC reading, base seconds and the VWC and EC factors; for `manual`, the HA `user_id`; for `drain`, the slot.
   - **Plan:** planned seconds, and the flow rate that turned them into planned litres, snapshotted so a later config edit cannot rewrite history.
   - **Timestamps:** `requested_at`, `on_commanded_at`, `on_confirmed_at`, `off_commanded_at` and `off_confirmed_at`.
   - **Outcome:** the state, the suppression reason or abort cause, and whether OFF was read back.
   - **Volumes:** `charged_l`, `estimated_l`, the evidence kind, and for `not_delivered` the window in which water may have moved.
   - **Deliberately left out:** sensor series, config snapshots beyond that flow rate, notification text, user names, and the OFF-retry chatter (the Safety Ledger's). The stable id is what makes a future Grow Run projection idempotent (ADR-0038).
7. **An Unconfirmed Pump Cycle** charges nothing. Its attempt records the window from the ON command to OFF read back, at most about 16 s, for anyone reconciling a tank drop. Two of them at most can precede the fault that the third latches, which is well inside what a runaway backstop is for.
8. **Metered evidence.**
   - **What it adds:** `metered_l`, together with what produced it: the meter entity, `cumulative_total` or `rate`, and the configured unit. Research found no unit or accumulation convention across controllers (#545).
   - **Short and over** are judged against `estimated_l`, never the plan, because an aborted shot is not short. The tolerance belongs to the map's flow-meter configuration item, and so does whether `metered_l` replaces the runtime estimate in [[Aggregate Water Use]].
   - **Effect on the cap:** a meter can only **raise** the charge, to `max(charged_l, metered_l)`, and like ADR-0054's tank disagreement it is evidence and never a gate.
9. **Restart.** An attempt still open at start is closed as `interrupted` and keeps its confirm-ON charge.
   - **Its pump reads ON:** the pump is **ours, not a person's**. It is switched off and read back, with the existing fault on failure, whatever `unexpected_on_policy` says.
   - **Its pump reads OFF:** the attempt closes with an end time bounded by the last evidence.
   - **A pump reading ON with no open attempt** is an [[Unexpected On]], exactly as before.
   - Nothing is replayed. The In-flight Marker keeps its counter; the question it could not answer, whose run this is, now belongs to the attempt.

## Considered Options

- **Put attempts in the Safety Ledger.** It already writes through and fails closed, but its 500 rows are shared by every growspace, so shot rows would push faults and acknowledgements out.
- **Put attempts in `IrrigationSafetyStore` under a key of their own.** That store is fail-closed and written through already, but it is one JSON file, and every shot would rewrite every growspace's week.
- **Use Home Assistant's Recorder.** It purges, commits in batches, and cannot hold cycles when unreadable, so it cannot be the cap's source.
- **Keep ADR-0054's `{date, cycles, liters}` record beside the attempts.** Two stores written at the same moment about the same shot would eventually disagree, and the one that enforces would be the one nobody can audit.
- **Record steering withholds.** One row a minute, about decisions not to ask.

## Consequences

- ADR-0054's storage (item 4) is replaced; its rule stands. Dispensed Volume is today's charges summed over the growspace's attempts.
- A crash mid-shot under the default `alert` policy no longer leaves our own pump running as a person's: it is switched off at start. #854 first answered "ours" from the In-flight Marker, which is kept until its pump reads OFF, but the marker is written at confirm-ON, so a crash between the ON command and its confirmation still read as an Unexpected On. The open attempt closes that gap (#884); the marker still answers when the attempts could not be read.
- `irrigation_flow_sensors` stays what it is, a field no code reads as a measurement. It used to switch Tank-Derived Water Mode off, and since #853 it does not (ADR-0017, amended). ADR-0064 retires it in favour of `flow_meters`, whose entries are never promoted from it.
