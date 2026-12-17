# Skia auto-update failed: chrome/m161

The automated Skia update detected `chrome/m161`, dispatched `Build Skia`, and the build needs attention before a release can be published.

- Failed run: https://github.com/danielraffel/skia-builder/actions/runs/50009146934
- Failing head branch: `main`
- Failing head SHA: `8eb758f1259b2d405d01af59d8705958de34d71e`
- Target Skia branch: `chrome/m161`
- Run status when reported: `queued`
- Detection reason: `stale queued workflow for 161 minutes`
- Created at: `2026-12-17T08:20:55Z`
- Updated at: `2026-12-17T10:44:51Z`

## Failed or stalled jobs

- No failed jobs were available yet. The workflow stayed `queued` for 161 minutes.

## Expected handling

1. Inspect the failed or stalled jobs and logs.
2. Make the smallest repository change needed to restore the `chrome/m161` build.
3. Re-run only the failed platform with `Build Skia` and `skip_release=true` (for example, `-f platforms=visionos`). Do not dispatch `platforms=all` for an isolated matrix failure.
4. Let one complete `platforms=all` run publish the release after every required platform passes.

