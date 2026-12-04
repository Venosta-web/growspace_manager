# Gate a Supplemental Light on every Plant's Current Stage Age

A Supplemental Light can carry one optional Stage Requirement, shared by all of its windows: a Current Stage and optional inclusive lower and upper bounds, written in days or weeks. Day 0 is the stage's Effective Date and week 1 covers days 1–7, the same week arithmetic feed-EC selection uses. Age is Current Stage Age rather than Lifetime Stage Days, so a Plant that re-enters a stage after a Reveg starts a new count.

Every Plant in the growspace must qualify, and an empty growspace never does. Supplemental light is extra intensity for a cohort, so the most vulnerable Plant decides; a Plant whose Stage History cannot be trusted reads as Unknown Stage and never qualifies. We rejected the furthest-along rule that feed EC uses, because there it errs toward the older cohort and here that would light a seedling for the sake of its neighbours.

Eligibility is decided on the same reconcile as the windows: on committed Plant moves and transitions, on the minute tick that carries an age across local midnight, and at startup. A Plant that makes an active window ineligible switches the output off at once while automation has control; a Lights Manual Override still wins. The status names the first Plant, in grid order, that does not qualify.
