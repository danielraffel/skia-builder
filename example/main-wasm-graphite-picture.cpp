// Draws with Graphite on a browser canvas so the published wasm archive is
// proven by pixels, not only by linking. Page: graphite-picture.html.

#include <emscripten/emscripten.h>
#include <emscripten/heap.h>
#include <emscripten/html5.h>
#include <malloc.h>
#include <webgpu/webgpu_cpp.h>

#include "include/codec/SkCodec.h"
#include "include/codec/SkPngDecoder.h"
#include "include/core/SkCanvas.h"
#include "include/core/SkData.h"
#include "include/core/SkFont.h"
#include "include/core/SkFontMgr.h"
#include "include/core/SkImage.h"
#include "include/core/SkPaint.h"
#include "include/core/SkString.h"
#include "include/core/SkSurface.h"
#include "include/core/SkTypeface.h"
#include "include/effects/SkRuntimeEffect.h"
#include "include/gpu/graphite/BackendTexture.h"
#include "include/gpu/graphite/Context.h"
#include "include/gpu/graphite/ContextOptions.h"
#include "include/gpu/graphite/Image.h"
#include "include/gpu/graphite/Recorder.h"
#include "include/gpu/graphite/Recording.h"
#include "include/gpu/graphite/Surface.h"
#include "include/gpu/graphite/dawn/DawnBackendContext.h"
#include "include/gpu/graphite/dawn/DawnGraphiteTypes.h"
#include "include/ports/SkFontMgr_empty.h"
#include "picture_assets.h"

#include <string>
#include <vector>

EM_JS(void, pageFailed, (const char* reason), { Module.pageFailed(UTF8ToString(reason)); });
EM_JS(void, pageSubmitted, (), { Module.pageSubmitted(); });
EM_JS(void, pageFrame, (int frame, double ms, double heapBytes, double heapInUse),
      { Module.pageFrame(frame, ms, heapBytes, heapInUse); });
EM_JS(int, pageOption, (const char* name), { return Module.options.has(UTF8ToString(name)); });
EM_JS(int, pageScene, (), {
    return ["rects", "text", "images", "animation"].indexOf(Module.options.get("scene") || "rects");
});

namespace {

constexpr int kSize = 256;

// Position dependent, so a flat or misplaced fill cannot match two samples.
constexpr char kShader[] =
        "uniform float blue;"
        "half4 main(float2 p) { return half4(p.x / 256, p.y / 256, blue, 1); }";

enum Scene { kRects, kText, kImages, kAnimation };
constexpr int kFrames = 161;

// Static because the GPU is still working after a task returns. No tick function
// means the context never yields, so nothing may sync.
struct State {
    wgpu::Surface canvasSurface;
    wgpu::TextureFormat format;
    std::unique_ptr<skgpu::graphite::Context> context;
    std::unique_ptr<skgpu::graphite::Recorder> recorder;
    sk_sp<SkTypeface> typeface;
    sk_sp<SkImage> pixels;
    sk_sp<SkImage> decoded;
    int scene = kRects;
    int frame = 0;
} state;

bool loadTypeface() {
    const size_t size = pageOption("no-font") ? 0 : sizeof(kTestFont);
    state.typeface = SkFontMgr_New_Custom_Empty()->makeFromData(
            SkData::MakeWithoutCopy(kTestFont, size));
    if (!state.typeface) {
        pageFailed("typeface creation failed");
    }
    return state.typeface != nullptr;
}

bool loadImages() {
    // Top left, top right, bottom left, bottom right.
    static constexpr uint8_t kRgba[] = {220, 40, 20, 255, 30,  180, 50,  255,
                                        40,  60, 210, 255, 240, 240, 240, 255};
    const SkColorType order =
            pageOption("swap-channels") ? kBGRA_8888_SkColorType : kRGBA_8888_SkColorType;
    auto raster = SkImages::RasterFromData(SkImageInfo::Make(2, 2, order, kOpaque_SkAlphaType),
                                           SkData::MakeWithoutCopy(kRgba, sizeof(kRgba)), 8);
    SkCodec::Result result;
    auto codec = SkPngDecoder::Decode(SkData::MakeWithoutCopy(kTestPng, sizeof(kTestPng)), &result);
    if (!codec) {
        pageFailed("PNG decoder rejected the data");
        return false;
    }
    auto [png, decodeResult] = codec->getImage();
    if (!png || decodeResult != SkCodec::kSuccess) {
        pageFailed("PNG decode failed");
        return false;
    }
    // Graphite drops draws of raster images, so upload them explicitly.
    state.pixels = SkImages::TextureFromImage(state.recorder.get(), raster);
    state.decoded = SkImages::TextureFromImage(state.recorder.get(), png);
    if (!state.pixels || !state.decoded) {
        pageFailed("image texture upload failed");
        return false;
    }
    return true;
}

bool drawRects(SkCanvas* canvas) {
    SkPaint solid;
    solid.setColor(SkColorSetRGB(224, 128, 32));
    canvas->drawRect(SkRect::MakeLTRB(24, 24, 104, 88), solid);

    auto [effect, error] = SkRuntimeEffect::MakeForShader(SkString(kShader));
    if (!effect) {
        pageFailed(error.c_str());
        return false;
    }
    SkRuntimeShaderBuilder builder(std::move(effect));
    builder.uniform("blue") = 0.25f;
    SkPaint shaded;
    shaded.setShader(builder.makeShader());
    canvas->drawRect(SkRect::MakeLTRB(128, 144, 232, 232), shaded);
    return true;
}

void drawText(SkCanvas* canvas) {
    SkFont font(state.typeface, 64);
    font.setHinting(SkFontHinting::kNone);
    font.setEdging(SkFont::Edging::kAntiAlias);
    font.setSubpixel(false);
    SkPaint paint;
    paint.setColor(SkColorSetRGB(250, 250, 250));
    const std::string text = pageOption("wrong-text") ? "TL" : "LT";
    canvas->drawSimpleText(
            text.data(), text.size(), SkTextEncoding::kUTF8, 16, 80, font, paint);
}

void drawImages(SkCanvas* canvas) {
    const SkSamplingOptions nearest(SkFilterMode::kNearest);
    canvas->drawImageRect(state.pixels, SkRect::MakeLTRB(32, 32, 96, 96), nearest);
    canvas->drawImage(state.decoded, 160, 40, nearest);
}

// The canvas texture belongs to the current browser task, so everything from
// acquiring it to reading it back happens in one call.
bool drawFrame() {
    wgpu::SurfaceTexture target;
    state.canvasSurface.GetCurrentTexture(&target);
    if (!target.texture) {
        pageFailed("no canvas texture");
        return false;
    }
    auto texture = skgpu::graphite::BackendTextures::MakeDawn(target.texture.Get());
    const SkColorType colorType = state.format == wgpu::TextureFormat::BGRA8Unorm
                                          ? kBGRA_8888_SkColorType
                                          : kRGBA_8888_SkColorType;
    auto surface = SkSurfaces::WrapBackendTexture(
            state.recorder.get(), texture, colorType, nullptr, nullptr);
    if (!surface) {
        pageFailed("Graphite could not wrap the canvas texture");
        return false;
    }

    if (!pageOption("draw-nothing")) {
        SkCanvas* canvas = surface->getCanvas();
        canvas->clear(SkColorSetRGB(32, 96, 160));
        if (state.scene == kRects && !drawRects(canvas)) {
            return false;
        }
        if (state.scene == kText || state.scene == kAnimation) {
            drawText(canvas);
        }
        if (state.scene == kImages) {
            drawImages(canvas);
        }
        if (state.scene == kAnimation) {
            SkPaint moving;
            moving.setColor(SkColorSetRGB(224, 128, 32));
            const int x = 8 + (pageOption("freeze") ? 0 : state.frame);
            canvas->drawRect(SkRect::MakeXYWH(x, 150, 24, 24), moving);
        }
    }

    auto recording = state.recorder->snap();
    if (!recording) {
        pageFailed("Graphite recording failed");
        return false;
    }
    skgpu::graphite::InsertRecordingInfo info;
    info.fRecording = recording.get();
    if (state.context->insertRecording(info) != skgpu::graphite::InsertStatus::kSuccess) {
        pageFailed("insertRecording failed");
        return false;
    }
    if (!state.context->submit()) {
        pageFailed("submit failed");
        return false;
    }
    // Without a tick, this is what releases the resources of finished frames.
    state.context->checkAsyncWorkCompletion();
    // No Present call: the browser presents when this task returns.
    return true;
}

bool animate(double, void*) {
    const double start = emscripten_get_now();
    if (!drawFrame()) {
        return false;
    }
    const double ms = emscripten_get_now() - start;
    if (pageOption("leak")) {
        static std::vector<std::vector<char>> leaked;
        leaked.emplace_back(256 * 1024);
    }
    const struct mallinfo heap = mallinfo();
    pageFrame(state.frame, ms, emscripten_get_heap_size(), heap.uordblks);
    if (++state.frame < kFrames) {
        return true;
    }
    pageSubmitted();
    return false;
}

void start(wgpu::Instance instance, wgpu::Adapter adapter, wgpu::Device device) {
    wgpu::EmscriptenSurfaceSourceCanvasHTMLSelector selector;
    selector.selector = "#picture";
    wgpu::SurfaceDescriptor surfaceDescriptor;
    surfaceDescriptor.nextInChain = &selector;
    state.canvasSurface = instance.CreateSurface(&surfaceDescriptor);
    wgpu::SurfaceCapabilities capabilities;
    if (!state.canvasSurface ||
        state.canvasSurface.GetCapabilities(adapter, &capabilities) != wgpu::Status::Success ||
        capabilities.formatCount == 0) {
        return pageFailed("canvas surface creation failed");
    }

    wgpu::SurfaceConfiguration configuration;
    configuration.device = device;
    configuration.format = state.format = capabilities.formats[0];
    configuration.usage = wgpu::TextureUsage::RenderAttachment |
                          wgpu::TextureUsage::TextureBinding | wgpu::TextureUsage::CopySrc |
                          wgpu::TextureUsage::CopyDst;
    configuration.width = kSize;
    configuration.height = kSize;
    state.canvasSurface.Configure(&configuration);

    skgpu::graphite::DawnBackendContext backend{instance, device, device.GetQueue()};
    state.context = skgpu::graphite::ContextFactory::MakeDawn(backend, {});
    if (!state.context) {
        return pageFailed("Graphite context creation failed");
    }
    state.recorder = state.context->makeRecorder();
    state.scene = pageScene();
    if (state.scene == kText || state.scene == kAnimation) {
        if (!loadTypeface()) {
            return;
        }
    }
    if (state.scene == kImages && !loadImages()) {
        return;
    }
    if (state.scene == kAnimation) {
        emscripten_request_animation_frame_loop(animate, nullptr);
    } else if (drawFrame()) {
        pageSubmitted();
    }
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
                            start(instance, adapter, device);
                        });
            });
    emscripten_exit_with_live_runtime();
}
