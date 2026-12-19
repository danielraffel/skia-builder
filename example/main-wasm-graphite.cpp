#include <cstdio>
#include <cstdlib>

#include <emscripten/emscripten.h>
#include <webgpu/webgpu_cpp.h>

#include "include/core/SkCanvas.h"
#include "include/core/SkImageInfo.h"
#include "include/core/SkSurface.h"
#include "include/gpu/graphite/Context.h"
#include "include/gpu/graphite/ContextOptions.h"
#include "include/gpu/graphite/Recorder.h"
#include "include/gpu/graphite/Recording.h"
#include "include/gpu/graphite/Surface.h"
#include "include/gpu/graphite/dawn/DawnBackendContext.h"

namespace {

void finish(const char* message, int status) {
    std::puts(message);
    emscripten_force_exit(status);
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
