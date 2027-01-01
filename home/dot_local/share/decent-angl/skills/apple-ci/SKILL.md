---
name: apple-ci
description: Use before Apple app builds, Xcode, simulator checks or Mini CI. Route Redapp full verification and iOS smoke tests through Xcode Cloud on nous.
---

# Apple app checks

Run cheap Linux checks first. Use the shared manual Xcode Cloud workflow for
eligible simulator builds, unit tests, UI smoke tests and Redapp full checks. Never start ad hoc CI on
the personal mini, including when Cloud is blocked. Respect offline sessions.
Do not duplicate an existing equivalent job. For an explicit zero-cloud
request, keep work local and report the remaining Apple check.

## Redapp full verification on nous

Use `scripts/work.py verify` on clean current main for a requested full
fleet check. The integrated `mise run clients` keeps non-Apple checks on
nous. Its Apple stage and `scripts/sync.sh --check` use Xcode Cloud
**Fleet Apple Verification**. Check for the Cloud route first in older
worktrees. Never run legacy Mini verification or use smoke as a substitute.
Use `XCODE_FLEET_PROJECT=redapp-full xcode-fleet plan` for Apple-only
planning and that same profile for all direct fleet commands below.
Reuse the coordinator's request. Do not submit a second build.

Check the exact CI revision and source mapping, Blood version, macOS
Release, iOS, tvOS with and without Top Shelf, and all ten Reach cases
on both iPhone and iPad. If blocked, report the missing evidence.
Production signing, DMG, archives and hardware require separate checks.

## Smoke checks and fleet commands on nous

1. From the app checkout run `xcode-fleet plan`. It matches GitHub origin
   against the approved registry. Inkjoin and Redapp each have an isolated
   iPhone pilot. An unknown repo needs separate approval and Apple setup.
   Never add permissions, distribute, upgrade, or change release automation
   to get a smoke result.
2. If the checkout differs, prepare only the requested change on the clean
   pilot identified by the plan. Check the remote and existing diff first.
   Bring in reviewed, already hosted main changes as needed. For unpublished
   work transfer only the approved diff and its required inputs. Never push
   unpublished history or mirror working trees. Verify project membership,
   dependencies and test plan. Regenerate the checked-in Xcode project when
   needed. Review all outgoing commits and push only the authorized CI
   branch. Keep Redapp's pilot held outside the delivery queue. Never merge
   the pilot back into main. A different app revision needs its own evidence.
3. In the clean pilot run `xcode-fleet plan` again. Confirm the intended SHA,
   then `xcode-fleet run` for the requested check. This reuses matching runs
   and otherwise requests one manual run. No repeat POST or blind retry.
   For the remaining commands export `XCODE_FLEET_PROJECT` using the plan's
   project key, e.g. `export XCODE_FLEET_PROJECT=redapp`.
4. Exit 3 means pending. Save the ID and poll `xcode-fleet status ID` at
   minute intervals through completion. Run `xcode-fleet fetch ID` once for
   logs, tests, screenshots and issues. Exit 1 means failed or mismatched.
   Exit 2 means blocked or command error. Verify SHA, individual tests and
   destination. Report failures with evidence, fix the cause and test the
   changed commit. Keep artifacts private.
5. `xcode-fleet report` shows the shared budget. Respect the five-hour reserve,
   outstanding requests and 24-hour usage check. Reconcile only an observed
   Apple Team Usage reading. Never estimate billed minutes from wall time.
   See `~/src/worktrees/inkjoin-cloud/docs/xcode-cloud.md` for setup.

Use a developer Mac for interactive Simulator, profiling and exploratory
checks and actual devices for hardware behavior. The mini may sign API
requests and extract small results. Keep separately required release,
device and full-platform verification gates intact. The iPhone smoke plan
cannot satisfy them. Report missing coverage instead of starting extra
Mini work. Do not repeat purchasing advice unless asked.
