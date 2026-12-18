#include <webgpu/webgpu_cpp.h>

#include "include/core/SkPaint.h"
#include "include/core/SkColor.h"
#include "include/core/SkRect.h"
#include "include/gpu/graphite/BackendTexture.h"
#include "include/gpu/graphite/Context.h"
#include "include/gpu/graphite/ContextOptions.h"
#include "include/gpu/graphite/GraphiteTypes.h"
#include "include/gpu/graphite/Recorder.h"
#include "include/gpu/graphite/Recording.h"
#include "include/gpu/graphite/Surface.h"
#include "include/gpu/graphite/dawn/DawnBackendContext.h"
#include "include/gpu/graphite/dawn/DawnTypes.h"

// Compile-only consumer smoke test. The browser supplies the WebGPU device
// through emdawnwebgpu, so this lane deliberately does not launch a browser.
int main() {
    wgpu::Instance instance = wgpu::CreateInstance();
    if (!instance) return 1;
    skgpu::graphite::DawnBackendContext backend;
    auto context = skgpu::graphite::ContextFactory::MakeDawn(backend, {});
    if (!context) return 2;
    auto recorder = context->makeRecorder();
    if (!recorder) return 3;
    auto paint = SkPaint(SkColors::kRed);
    auto rect = SkRect::MakeWH(32, 32);
    auto recording = recorder->snap();
    return (recording && rect.width() > 0 && paint.getColor4f() == SkColors::kRed) ? 0 : 4;
}
