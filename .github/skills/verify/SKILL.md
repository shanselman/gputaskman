---
name: verify
description: Verify gputaskman changes with hardware-independent WSL2 replay and report what still needs a physical GPU.
---

Verification alone does not authorize edits, fixes, commits or releases. Record `git rev-parse HEAD`
and `git status --short` before checking. Use only sanitized fixtures, never raw process
lists, command lines, paths or uploads.

From the repository root, run `pwsh -NoProfile -File .\scripts\verify.ps1`. Without PowerShell,
run `uv run --locked python -m unittest -v tests.test_wslhost`. Require both cases below to
run and pass. A nonzero exit, missing case or skip is not a pass.

- **Replay:** `tests/test_wslhost.py` reuses rounded context sizes and ordering measured on
  WSL2. PIDs, times and the Windows counter envelope are synthetic. The new job shows `512 MB*`;
  the older jobs stay `3.05 GB?` and `2.12 GB?`. JSON keeps all three inferred and counts
  the `5.67 GB` VM total only once.
- **Synthetic regression:** An invalid VM memory reading must show `n/a` with a reason and
  `null` for the total and guest inference, not a partial 3 GiB. The next complete sample recovers.

Run focused tests for the change too. Report failures with expected and observed behavior.
Recheck HEAD and the working tree before reporting. If either changed, discard stale results:
rerun affected checks or mark them unverified.

Report the current revision, local changes and one verdict each for **Build**, **Behavior**,
**Hardware** and **Release**: `pass`, `fail`, `unverified` or `not applicable`. Give the exact
command and evidence or the reason for each verdict. Replay proves behavior only, not a build,
[live hardware](../../../AGENTS.md#verify) or a release.
