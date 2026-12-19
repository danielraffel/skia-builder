# Skia auto-update failed: chrome/m161

The automated Skia update detected `chrome/m161`, dispatched `Build Skia chrome/m161-attested.2 release`, and the build needs attention before a release can be published.

- Failed run: https://github.com/danielraffel/skia-builder/actions/runs/50556549830
- Failing head branch: `main`
- Failing head SHA: `df27b46b562fa60f758735ab9296f15c0045e056`
- Target Skia branch: `chrome/m161`
- Run status when reported: `unknown`
- Detection reason: `completed workflow failure`
- Created at: `unknown`
- Updated at: `unknown`

## Failed or stalled jobs

- [release-preflight](https://github.com/danielraffel/skia-builder/actions/runs/50556549830/job/155997155293)

## Expected handling

1. Inspect the failed or stalled jobs and logs.
2. Make the smallest repository change needed to restore the `chrome/m161` build.
3. Re-run only the failed platform with `Build Skia` and `skip_release=true` (for example, `-f platforms=visionos`). Do not dispatch `platforms=all` for an isolated matrix failure.
4. Let one complete `platforms=all` run publish the release after every required platform passes.

