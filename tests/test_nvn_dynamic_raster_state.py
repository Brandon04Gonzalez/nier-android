#!/usr/bin/env python3
"""Check production dynamic-state tracking with recorded Vulkan command calls.

No game data or GPU is needed. The fixture compiles the actual binding, reset,
dynamic-state and raster emission functions; it does not model their logic.
Run with Python 3 and a C++17 compiler.
"""
from pathlib import Path
import os
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]
PRELUDE = r'''
#include <algorithm>
#include <array>
#include <cassert>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <string>
#include <vector>

using VkCommandBuffer = uint64_t;
using VkPipeline = uint64_t;
using VkIndexType = uint32_t;
using VkDynamicState = uint32_t;
constexpr uint64_t VK_NULL_HANDLE = 0;
constexpr uint32_t VK_INDEX_TYPE_UINT16 = 1, VK_PIPELINE_BIND_POINT_GRAPHICS = 0;
constexpr uint32_t VK_STENCIL_FACE_FRONT_AND_BACK = 3;
enum { VK_DYNAMIC_STATE_VIEWPORT, VK_DYNAMIC_STATE_SCISSOR, VK_DYNAMIC_STATE_BLEND_CONSTANTS,
       VK_DYNAMIC_STATE_STENCIL_REFERENCE, VK_DYNAMIC_STATE_STENCIL_COMPARE_MASK,
       VK_DYNAMIC_STATE_STENCIL_WRITE_MASK, VK_DYNAMIC_STATE_DEPTH_BIAS };
struct VkViewport { float x = 0, y = 0, width = 0, height = 0, minDepth = 0, maxDepth = 0; };
struct VkRect2D { struct { int32_t x = 0, y = 0; } offset; struct { uint32_t width = 0, height = 0; } extent; };
struct Upload { uint64_t buffer = 0, offset = 0; };
struct DepthStencilInfo { bool depth_test = false, depth_write = false; uint32_t depth_func = 0; };
struct State {
    uint8_t stencil_ref[2] = {}, stencil_compare_mask[2] = {}, stencil_write_mask[2] = {};
    float bias_factor = 0, bias_units = 0, bias_clamp = 0, blend_color[4] = {};
    DepthStencilInfo depth;
} g_state;
struct Features { bool depthBiasClamp = true; } features;
const Features& vk_features() { return features; }
enum { Bind, Viewport, Scissor, Blend, Reference, Compare, Write, Bias, CallKinds };
std::array<uint64_t, CallKinds> calls{};
std::array<uint32_t, 3> last_stencil{};
std::array<float, 3> last_bias{};
VkCommandBuffer last_cb = 0;
void record(int kind, VkCommandBuffer cb) { ++calls[kind]; last_cb = cb; }
void p_vkCmdBindPipeline(VkCommandBuffer cb, uint32_t point, VkPipeline) {
    assert(point == VK_PIPELINE_BIND_POINT_GRAPHICS); record(Bind, cb);
}
void p_vkCmdSetViewport(VkCommandBuffer cb, uint32_t, uint32_t, const VkViewport*) { record(Viewport, cb); }
void p_vkCmdSetScissor(VkCommandBuffer cb, uint32_t, uint32_t, const VkRect2D*) { record(Scissor, cb); }
void p_vkCmdSetBlendConstants(VkCommandBuffer cb, const float*) { record(Blend, cb); }
using PFN_vkCmdSetStencilReference = void (*)(VkCommandBuffer, uint32_t, uint32_t);
void p_vkCmdSetStencilReference(VkCommandBuffer cb, uint32_t faces, uint32_t v) {
    assert(faces == VK_STENCIL_FACE_FRONT_AND_BACK); record(Reference, cb); last_stencil[0] = v;
}
void p_vkCmdSetStencilCompareMask(VkCommandBuffer cb, uint32_t faces, uint32_t v) {
    assert(faces == VK_STENCIL_FACE_FRONT_AND_BACK); record(Compare, cb); last_stencil[1] = v;
}
void p_vkCmdSetStencilWriteMask(VkCommandBuffer cb, uint32_t faces, uint32_t v) {
    assert(faces == VK_STENCIL_FACE_FRONT_AND_BACK); record(Write, cb); last_stencil[2] = v;
}
void p_vkCmdSetDepthBias(VkCommandBuffer cb, float units, float clamp, float factor) {
    record(Bias, cb); last_bias = {units, clamp, factor};
}
bool slow = false;
constexpr uint32_t kSlowState = 1;
bool draw_slow(uint32_t bit) { assert(bit == kSlowState); return slow; }
bool gpu_profile_on() { return false; }
void gpu_profile_count(int) {}
bool g_rendering = false, g_vertex_pending = false;
uint64_t g_vertex_visible_at = 0, g_pass_serial = 0, g_submit_ns = 0;
uint32_t g_pass_written = 0;
std::vector<int> g_linear_targets, g_late_write_backs;
void graphics_report_begin_submit() {}
void submit_lists_reset() {}
void sets_begin_submit() {}
void clears_begin_submit() {}
void dedup_reset() {}
void cache_begin_submit() {}
void written_reset() {}
void pipeline_begin_submit() {}
namespace plat { uint64_t monotonic_ns() { return 1; } }
'''

TESTS = r'''
void assert_dynamic(uint64_t ordinary, uint64_t raster) {
    assert(calls[Viewport] == ordinary && calls[Scissor] == ordinary && calls[Blend] == ordinary);
    assert(calls[Reference] == raster && calls[Compare] == raster && calls[Write] == raster && calls[Bias] == raster);
}
int main(int argc, char** argv) {
    assert(argc == 2);
    const std::string name = argv[1];
    if (name == "dynamic_declarations") {
        VkDynamicState states[7]; dyn_init(states);
        std::sort(states, states + 7);
        for (uint32_t i = 0; i < 7; ++i) assert(states[i] == i);
        return 0;
    }
    exercise_draw(1, 10);
    assert(calls[Bind] == 1 && g_bound.has_dynamic);
    assert_dynamic(1, 1);  // Includes the otherwise identical all-zero first raster state.
    if (name == "initial_zero") {
        assert((last_stencil == std::array<uint32_t, 3>{0, 0, 0}));
        assert((last_bias == std::array<float, 3>{0, 0, 0}));
        exercise_draw(1, 10);
        assert(calls[Bind] == 1); assert_dynamic(1, 1);
    } else if (name == "pipeline_change") {
        exercise_draw(1, 11); exercise_draw(1, 12); exercise_draw(1, 10);
        assert(calls[Bind] == 4); assert_dynamic(1, 1);
    } else if (name == "stencil_changes") {
        uint8_t* values[] = {g_state.stencil_ref, g_state.stencil_compare_mask, g_state.stencil_write_mask};
        uint64_t expected = 1;
        for (unsigned kind = 0; kind < 3; ++kind) {
            // Back-face fallback, then front-face preference; every raw input must be observed.
            values[kind][1] = uint8_t(9 + kind);
            exercise_draw(1, 20 + expected); assert_dynamic(1, ++expected);
            assert(last_stencil[kind] == 9 + kind);
            values[kind][0] = uint8_t(19 + kind);
            exercise_draw(1, 20 + expected); assert_dynamic(1, ++expected);
            assert(last_stencil[kind] == 19 + kind);
        }
    } else if (name == "bias_changes") {
        g_state.bias_units = 2.0f;
        exercise_draw(1, 11); assert_dynamic(1, 2);
        g_state.bias_factor = 1.5f;
        exercise_draw(1, 12); assert_dynamic(1, 3);
        g_state.bias_clamp = 3.5f;
        exercise_draw(1, 13); assert_dynamic(1, 4);
        assert((last_bias == std::array<float, 3>{2.0f, 3.5f, 1.5f}));
    } else if (name == "slack_changes") {
        g_state.depth = {true, false, 3};
        exercise_draw(1, 11); assert_dynamic(1, 2);
        assert((last_bias == std::array<float, 3>{-4.0f, 0.0f, -1.0f}));
        g_state.depth.depth_test = false;
        exercise_draw(1, 12); assert_dynamic(1, 3);
        assert((last_bias == std::array<float, 3>{0.0f, 0.0f, 0.0f}));
        g_state.depth.depth_test = true;
        exercise_draw(1, 13); assert_dynamic(1, 4);
        g_state.depth.depth_write = true;
        exercise_draw(1, 14); assert_dynamic(1, 5);
        assert((last_bias == std::array<float, 3>{0.0f, 0.0f, 0.0f}));
    } else if (name == "other_dynamic_state") {
        VkViewport vp{}; vp.width = 1280; vp.height = 720;
        VkRect2D sc{}; sc.extent = {1280, 720};
        g_state.blend_color[2] = 0.5f;
        exercise_draw(1, 11, vp, sc); assert_dynamic(2, 1);
        exercise_draw(1, 12, vp, sc); assert_dynamic(2, 1);
    } else if (name == "new_command_buffer") {
        exercise_draw(2, 10);
        assert(calls[Bind] == 2 && last_cb == 2); assert_dynamic(2, 2);
    } else if (name == "new_submit") {
        draw_begin_submit();
        assert(!g_bound.has_dynamic);
        exercise_draw(1, 10);  // Even a reused command-buffer handle must start afresh.
        assert(calls[Bind] == 2); assert_dynamic(2, 2);
    } else if (name == "masked_clear") {
        // The clear pipeline sets viewport/scissor and has static raster state.
        p_vkCmdBindPipeline(1, VK_PIPELINE_BIND_POINT_GRAPHICS, 99);
        VkViewport vp{}; VkRect2D sc{};
        p_vkCmdSetViewport(1, 0, 1, &vp); p_vkCmdSetScissor(1, 0, 1, &sc);
        pass_mark_written(1);
        assert(!g_bound.has_dynamic && g_pass_written == 1);
        exercise_draw(1, 10);
        assert(calls[Bind] == 3 && calls[Viewport] == 3 && calls[Scissor] == 3);
        assert(calls[Blend] == 2 && calls[Reference] == 2 && calls[Compare] == 2 && calls[Write] == 2 && calls[Bias] == 2);
    } else if (name == "slow_mode") {
        slow = true;
        exercise_draw(1, 10); exercise_draw(1, 10);
        assert(calls[Bind] == 3); assert_dynamic(3, 3);
    } else {
        assert(false);
    }
}
'''


def function(source, signature):
    start = source.index(signature)
    brace = source.index("{", start)
    depth, end = 1, brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end] + "\n"


def main():
    nvn = ROOT / "runtime/src/nvn"
    draw = (nvn / "nvn_draw.cpp").read_text()
    raster = (nvn / "nvn_raster.cpp").read_text()
    pipeline = (nvn / "nvn_pipeline.cpp").read_text()
    body = draw[draw.index("struct Bound {"):draw.index("template <typename T>")]
    body += function(draw, "template <typename T>\nbool same_bytes(")
    for signature in ("float equal_slack_units(", "bool equal_slack_pass(", "void raster_dynamic("):
        body += function(raster, signature)
    for signature in ("void set_dynamic(", "void draw_begin_submit(", "void pass_mark_written("):
        body += function(draw, signature)
    body += function(pipeline, "void dyn_init(")
    start = draw.index("    if (g_bound.cb != cb || draw_slow(kSlowState))")
    end = draw.index("    bind_sets(cb, VK_PIPELINE_BIND_POINT_GRAPHICS, layout);", start)
    body += "void exercise_draw(VkCommandBuffer cb, VkPipeline pipeline, const VkViewport& vp = {}, const VkRect2D& sc = {}) {\n"
    body += draw[start:end] + "    set_dynamic(cb, vp, sc);\n}\n"
    cases = ("dynamic_declarations", "initial_zero", "pipeline_change", "stencil_changes", "bias_changes",
             "slack_changes", "other_dynamic_state", "new_command_buffer", "new_submit", "masked_clear", "slow_mode")
    env = os.environ.copy()
    for key in ("NX_OLD_STENCIL", "NX_DEPTH_BIAS_UNITS", "NX_EQUAL_SLACK", "NX_GREATER_SLACK"):
        env.pop(key, None)
    with tempfile.TemporaryDirectory(prefix="nvn-dynamic-raster-") as tmp:
        src, exe = Path(tmp) / "test.cpp", Path(tmp) / "test"
        src.write_text(PRELUDE + body + TESTS)
        subprocess.run([os.environ.get("CXX", "c++"), "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                        str(src), "-o", str(exe)], check=True)
        for case in cases:
            subprocess.run([str(exe), case], env=env, check=True)
            print("PASS", case, flush=True)


if __name__ == "__main__":
    main()
