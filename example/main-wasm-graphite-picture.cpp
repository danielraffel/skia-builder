// Draws one frame with Graphite on a browser canvas so the published wasm
// archive is proven by pixels, not only by linking. Page: graphite-picture.html.

#include <emscripten/emscripten.h>
#include <webgpu/webgpu_cpp.h>

#include "include/core/SkCanvas.h"
#include "include/core/SkPaint.h"
#include "include/core/SkString.h"
#include "include/core/SkSurface.h"
#include "include/effects/SkRuntimeEffect.h"
#include "include/gpu/graphite/BackendTexture.h"
#include "include/gpu/graphite/Context.h"
#include "include/gpu/graphite/ContextOptions.h"
#include "include/gpu/graphite/Recorder.h"
#include "include/gpu/graphite/Recording.h"
#include "include/gpu/graphite/Surface.h"
#include "include/gpu/graphite/dawn/DawnBackendContext.h"
#include "include/gpu/graphite/dawn/DawnGraphiteTypes.h"

EM_JS(void, pageFailed, (const char* reason), { Module.pageFailed(UTF8ToString(reason)); });
EM_JS(void, pageSubmitted, (), { Module.pageSubmitted(); });
EM_JS(int, pageDraws, (), { return Module.drawNothing ? 0 : 1; });

namespace {

constexpr int kSize = 256;

// Position dependent, so a flat or misplaced fill cannot match two samples.
constexpr char kShader[] =
        "uniform float blue;"
        "half4 main(float2 p) { return half4(p.x / 256, p.y / 256, blue, 1); }";

// The canvas texture belongs to the current browser task, so everything from
// acquiring it to reading it back happens in one call.
void draw(wgpu::Instance instance, wgpu::Adapter adapter, wgpu::Device device) {
    wgpu::EmscriptenSurfaceSourceCanvasHTMLSelector selector;
    selector.selector = "#picture";
    wgpu::SurfaceDescriptor surfaceDescriptor;
    surfaceDescriptor.nextInChain = &selector;
    wgpu::Surface canvasSurface = instance.CreateSurface(&surfaceDescriptor);
    wgpu::SurfaceCapabilities capabilities;
    if (!canvasSurface ||
        canvasSurface.GetCapabilities(adapter, &capabilities) != wgpu::Status::Success ||
        capabilities.formatCount == 0) {
        return pageFailed("canvas surface creation failed");
    }

    wgpu::SurfaceConfiguration configuration;
    configuration.device = device;
    configuration.format = capabilities.formats[0];
    configuration.usage = wgpu::TextureUsage::RenderAttachment |
                          wgpu::TextureUsage::TextureBinding | wgpu::TextureUsage::CopySrc |
                          wgpu::TextureUsage::CopyDst;
    configuration.width = kSize;
    configuration.height = kSize;
    canvasSurface.Configure(&configuration);
    wgpu::SurfaceTexture target;
    canvasSurface.GetCurrentTexture(&target);
    if (!target.texture) {
        return pageFailed("no canvas texture");
    }

    // Static because the GPU is still working after this function returns. No
    // tick function means the context never yields, so nothing may sync.
    static std::unique_ptr<skgpu::graphite::Context> context;
    static std::unique_ptr<skgpu::graphite::Recorder> recorder;
    skgpu::graphite::DawnBackendContext backend{instance, device, device.GetQueue()};
    context = skgpu::graphite::ContextFactory::MakeDawn(backend, {});
    if (!context) {
        return pageFailed("Graphite context creation failed");
    }
    recorder = context->makeRecorder();
    auto texture = skgpu::graphite::BackendTextures::MakeDawn(target.texture.Get());
    const SkColorType colorType = configuration.format == wgpu::TextureFormat::BGRA8Unorm
                                          ? kBGRA_8888_SkColorType
                                          : kRGBA_8888_SkColorType;
    auto surface = SkSurfaces::WrapBackendTexture(
            recorder.get(), texture, colorType, nullptr, nullptr);
    if (!surface) {
        return pageFailed("Graphite could not wrap the canvas texture");
    }

    if (pageDraws()) {
        SkCanvas* canvas = surface->getCanvas();
        canvas->clear(SkColorSetRGB(32, 96, 160));
        SkPaint solid;
        solid.setColor(SkColorSetRGB(224, 128, 32));
        canvas->drawRect(SkRect::MakeLTRB(24, 24, 104, 88), solid);

        auto [effect, error] = SkRuntimeEffect::MakeForShader(SkString(kShader));
        if (!effect) {
            return pageFailed(error.c_str());
        }
        SkRuntimeShaderBuilder builder(std::move(effect));
        builder.uniform("blue") = 0.25f;
        SkPaint shaded;
        shaded.setShader(builder.makeShader());
        canvas->drawRect(SkRect::MakeLTRB(128, 144, 232, 232), shaded);
    }

    auto recording = recorder->snap();
    if (!recording) {
        return pageFailed("Graphite recording failed");
    }
    skgpu::graphite::InsertRecordingInfo info;
    info.fRecording = recording.get();
    if (context->insertRecording(info) != skgpu::graphite::InsertStatus::kSuccess) {
        return pageFailed("insertRecording failed");
    }
    if (!context->submit()) {
        return pageFailed("submit failed");
    }
    // No Present call: the browser presents when this task returns.
    pageSubmitted();
}

}  // namespace

int main() {
    static wgpu::Instance instance = wgpu::CreateInstance();
    if (!instance) {
        pageFailed("WebGPU instance creation failed");
        return 1;
    }
    instance.RequestAdapter(
            nullptr, wgpu::CallbackMode::AllowSpontaneous,
            [](wgpu::RequestAdapterStatus status, wgpu::Adapter adapter, wgpu::StringView) {
                if (status != wgpu::RequestAdapterStatus::Success) {
                    return pageFailed("WebGPU adapter request failed");
                }
                adapter.RequestDevice(
                        nullptr, wgpu::CallbackMode::AllowSpontaneous,
                        [adapter](wgpu::RequestDeviceStatus deviceStatus, wgpu::Device device,
                                  wgpu::StringView) {
                            if (deviceStatus != wgpu::RequestDeviceStatus::Success) {
                                return pageFailed("WebGPU device request failed");
                            }
                            draw(instance, adapter, device);
                        });
            });
    emscripten_exit_with_live_runtime();
}
