# Review log for ARCH.md and diagrams.md

## Round 1 (42 findings)

All 42 findings were applied, 2 of them only in part. Each line below is a rejected part or a choice between the
fixes a finding offered.

- Rejected, diagram finding (low, diagrams.md:10-71): the part that asks to add `status` to the WK→DOOR edge. The
  high finding on ARCH.md:264 removes `status` from the seat channel, so leaving it off that edge is now correct.
- Rejected in part, judge rulings (medium): the judge outputs were never saved to disk (grep finds none under
  SP/compare), so they cannot be saved now. Took the other fix: a legend line marks every judge position "per judge n,
  not on disk".
- Choice, two trees (high): ported and deleted tree is main `bf8cbbe`, as the brief defines it. Every count was redone
  with `wc -l` on `SP/compare/main-bf8` (git archive of bf8cbbe). a518423 appears only as `E/`, branch proto/evolve.
- Choice, process box (high): the `sandbox-exec` file-deny profile for seats and candidates, and no isolation claim
  for `process` rows until the step-6 test passes. A separate uid was not chosen, because it needs root setup on the
  operator's machine (inferred).
- Choice, consequence of the seq-gap finding (high): the token is HMAC over (seat, session n), not session start seq,
  because a start seq inside the token would show a seat a global seq. Session n fences a dead box the same way.
- Choice, separation as data (medium): the mechanism declares `separates: True`. A group-level flag would let a
  design forget it while using embargo. `try`'s no-leak probe catches a mechanism that forgets it (inferred).
- Choice, step order (medium): the Box seam and the `docker` candidate box moved into step 4, and step 5 runs on
  unified's existing loop and tokens with no isolation claim. A new step 9 for other harnesses renumbers the viewer
  to 10 and Modal to 11.
- Choice, Modal ports (low): gateway paths go through the server's one port (`/model/*` forwarded to the gateway's
  Unix socket). A second port stays as the alternative to check in step 11.
