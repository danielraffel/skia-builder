#include <cstdio>
#include <cstdlib>

#include <emscripten/emscripten.h>
#include <webgpu/webgpu_cpp.h>

#include "include/core/SkCanvas.h"
#include "include/core/SkFontMgr.h"
#include "include/core/SkImageInfo.h"
#include "include/core/SkStream.h"
#include "include/core/SkSurface.h"
#include "include/gpu/graphite/Context.h"
#include "include/gpu/graphite/ContextOptions.h"
#include "include/gpu/graphite/Recorder.h"
#include "include/gpu/graphite/Recording.h"
#include "include/gpu/graphite/Surface.h"
#include "include/gpu/graphite/dawn/DawnBackendContext.h"
#include "include/ports/SkFontMgr_empty.h"
#include "modules/skottie/include/Skottie.h"
#include "modules/skparagraph/include/FontCollection.h"
#include "modules/skparagraph/include/ParagraphBuilder.h"
#include "modules/skparagraph/include/ParagraphStyle.h"
#include "modules/skshaper/include/SkShaper_harfbuzz.h"
#include "modules/skunicode/include/SkUnicode_icu.h"
#include "modules/svg/include/SkSVGDOM.h"

namespace {

void finish(const char* message, int status) {
    std::puts(message);
    emscripten_force_exit(status);
}

// Text, SVG and Lottie, each from its own library in the archive.
bool drawModules(SkCanvas* canvas) {
    auto unicode = SkUnicodes::ICU::Make();
    auto fonts = SkFontMgr_New_Custom_Empty();
    auto collection = sk_make_sp<skia::textlayout::FontCollection>();
    collection->setDefaultFontManager(fonts);
    auto builder = skia::textlayout::ParagraphBuilder::make({}, collection, unicode);
    // Neither is drawn: the example has no font. Both still link in full.
    if (!unicode || !builder || !builder->Build() ||
        !SkShapers::HB::ShaperDrivenWrapper(unicode, fonts)) {
        return false;
    }

    static const char svg[] =
            "<svg xmlns='http://www.w3.org/2000/svg' width='8' height='8'>"
            "<rect width='8' height='8'/></svg>";
    SkMemoryStream stream(svg, sizeof(svg) - 1);
    auto dom = SkSVGDOM::Builder().make(stream);
    if (!dom) return false;
    dom->render(canvas);

    static const char lottie[] =
            "{\"v\":\"5.7.0\",\"fr\":30,\"ip\":0,\"op\":30,\"w\":8,\"h\":8,\"layers\":[]}";
    auto animation = skottie::Animation::Builder().make(lottie, sizeof(lottie) - 1);
    if (!animation) return false;
    animation->render(canvas);
    return true;
}

void record(wgpu::Instance instance, wgpu::Device device) {
    skgpu::graphite::DawnBackendContext backend{instance, device, device.GetQueue()};
    auto context = skgpu::graphite::ContextFactory::MakeDawn(backend, {});
    if (!context) {
        finish("Graphite context creation failed", EXIT_FAILURE);
        return;
    }
    auto recorder = context->makeRecorder();
    auto surface = SkSurfaces::RenderTarget(recorder.get(), SkImageInfo::MakeN32Premul(32, 32));
    if (!surface) {
        finish("Graphite surface creation failed", EXIT_FAILURE);
        return;
    }
    surface->getCanvas()->clear(SK_ColorRED);
    if (!drawModules(surface->getCanvas())) {
        finish("Text, SVG or Lottie setup failed", EXIT_FAILURE);
        return;
    }
    auto recording = recorder->snap();
    if (!recording) {
        finish("Graphite recording failed", EXIT_FAILURE);
        return;
    }
    finish("Graphite WebGPU recording created", EXIT_SUCCESS);
}

}  // namespace

int main() {
    wgpu::Instance instance = wgpu::CreateInstance();
    if (!instance) {
        finish("WebGPU instance creation failed", EXIT_FAILURE);
        return EXIT_FAILURE;
    }
    instance.RequestAdapter(
            nullptr, wgpu::CallbackMode::AllowSpontaneous,
            [instance](wgpu::RequestAdapterStatus status, wgpu::Adapter adapter, wgpu::StringView) {
                if (status != wgpu::RequestAdapterStatus::Success) {
                    finish("WebGPU adapter request failed", EXIT_FAILURE);
                    return;
                }
                adapter.RequestDevice(
                        nullptr, wgpu::CallbackMode::AllowSpontaneous,
                        [instance, adapter](wgpu::RequestDeviceStatus deviceStatus,
                                            wgpu::Device device, wgpu::StringView) {
                            if (deviceStatus != wgpu::RequestDeviceStatus::Success) {
                                finish("WebGPU device request failed", EXIT_FAILURE);
                                return;
                            }
                            record(instance, device);
                        });
            });
    emscripten_exit_with_live_runtime();
}
