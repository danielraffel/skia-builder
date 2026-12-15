# Skia auto-update failed: chrome/m161

The automated Skia update detected `chrome/m161`, dispatched `Build Skia`, and the build needs attention before a release can be published.

- Failed run: https://github.com/danielraffel/skia-builder/actions/runs/49517918145
- Failing head branch: `main`
- Failing head SHA: `49e5cdc27315dc78b60b8ea0ee14440e40ab3c5c`
- Target Skia branch: `chrome/m161`
- Run status when reported: `queued`
- Detection reason: `failed matrix job before workflow completion`
- Created at: `2026-12-15T10:23:09Z`
- Updated at: `2026-12-15T10:23:30Z`

## Failed or stalled jobs

- [build-skia (windows-11-arm, win, win-arm64, gpu, arm64, Release)](https://github.com/danielraffel/skia-builder/actions/runs/49517918145/job/152449588864)

## Expected handling

1. Inspect the failed or stalled jobs and logs.
2. Make the smallest repository change needed to restore the `chrome/m161` build.
3. Re-run only the failed platform with `Build Skia` and `skip_release=true` (for example, `-f platforms=visionos`). Do not dispatch `platforms=all` for an isolated matrix failure.
4. Let one complete `platforms=all` run publish the release after every required platform passes.

