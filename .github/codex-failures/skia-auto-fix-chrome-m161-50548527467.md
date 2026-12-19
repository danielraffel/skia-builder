# Skia auto-update failed: chrome/m161

The automated Skia update detected `chrome/m161`, dispatched `Build Skia chrome/m161-attested.2 release`, and the build needs attention before a release can be published.

- Failed run: https://github.com/danielraffel/skia-builder/actions/runs/50548527467
- Failing head branch: `main`
- Failing head SHA: `02dcedd0b72686edc6af7e9e0afc353f7d935da5`
- Target Skia branch: `chrome/m161`
- Run status when reported: `in_progress`
- Detection reason: `failed matrix job before workflow completion`
- Created at: `2026-12-19T22:34:11Z`
- Updated at: `2026-12-19T23:00:27Z`

## Failed or stalled jobs

- [build-skia (ubuntu-latest, wasm, graphite-webgpu, wasm32, Release, 161)](https://github.com/danielraffel/skia-builder/actions/runs/50548527467/job/155972243515)

## Expected handling

1. Inspect the failed or stalled jobs and logs.
2. Make the smallest repository change needed to restore the `chrome/m161` build.
3. Re-run only the failed platform with `Build Skia` and `skip_release=true` (for example, `-f platforms=visionos`). Do not dispatch `platforms=all` for an isolated matrix failure.
4. Let one complete `platforms=all` run publish the release after every required platform passes.

