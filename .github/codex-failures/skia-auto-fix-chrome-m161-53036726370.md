# Skia auto-update failed: chrome/m161

The automated Skia update detected `chrome/m161`, dispatched `Build Skia chrome/m161 test`, and the build needs attention before a release can be published.

- Failed run: https://github.com/danielraffel/skia-builder/actions/runs/53036726370
- Failing head branch: `main`
- Failing head SHA: `fdaae77f78e2cd9052390e2a6d7bdd8296bfc3d4`
- Target Skia branch: `chrome/m161`
- Run status when reported: `unknown`
- Detection reason: `completed workflow failure`
- Created at: `unknown`
- Updated at: `unknown`

## Failed or stalled jobs

- [build-skia (ubuntu-24.04, android, gpu, x86_64, Release)](https://github.com/danielraffel/skia-builder/actions/runs/53036726370/job/164227992558)
- [build-skia (ubuntu-24.04, android, gpu, arm64-v8a, Release)](https://github.com/danielraffel/skia-builder/actions/runs/53036726370/job/164227992575)

## Expected handling

1. Inspect the failed or stalled jobs and logs.
2. Make the smallest repository change needed to restore the `chrome/m161` build.
3. Re-run only the failed platform with `Build Skia` and `skip_release=true` (for example, `-f platforms=visionos`). Do not dispatch `platforms=all` for an isolated matrix failure.
4. Let one complete `platforms=all` run publish the release after every required platform passes.

