#!/usr/bin/env python3
"""Exercise production descriptor binding/state resets with a recording Vulkan stub.

No GPU or game data is needed. This compiles bind_sets, its tracking structures,
submit/log resets, slow-mode parsing and the masked-clear command sequence.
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
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <map>
#include <string>
#include <vector>
using VkCommandBuffer = uint64_t;
using VkPipeline = uint64_t;
using VkPipelineLayout = uint64_t;
using VkDescriptorSetLayout = uint64_t;
using VkDescriptorSet = uint64_t;
using VkPipelineBindPoint = uint32_t;
constexpr uint64_t VK_NULL_HANDLE = 0;
constexpr uint32_t VK_PIPELINE_BIND_POINT_GRAPHICS = 0, VK_PIPELINE_BIND_POINT_COMPUTE = 1;
constexpr uint32_t VK_SHADER_STAGE_FRAGMENT_BIT = 16;
enum : uint32_t { kSlowScratch = 1, kSlowEmptySets = 2, kSlowHandles = 4, kSlowState = 8, kSlowUploads = 16 };
struct VkWriteDescriptorSet { uint32_t tag = 0; };
struct VkDescriptorBufferInfo {};
struct VkDescriptorImageInfo {};
struct VkViewport {};
struct VkRect2D {};
struct Call {
    VkCommandBuffer cb; VkPipelineBindPoint point; VkPipelineLayout layout;
    uint32_t first; std::vector<VkDescriptorSet> sets; std::vector<uint32_t> offsets;
};
std::vector<Call> calls;
std::vector<char> events;
struct Applied { VkPipelineLayout layout = 0; std::array<VkDescriptorSet, 4> sets{}; std::vector<uint32_t> offsets; };
std::map<std::pair<VkCommandBuffer, VkPipelineBindPoint>, Applied> applied;
void p_vkCmdBindDescriptorSets(VkCommandBuffer cb, VkPipelineBindPoint point, VkPipelineLayout layout,
                              uint32_t first, uint32_t count, const VkDescriptorSet* sets,
                              uint32_t noff, const uint32_t* offsets) {
    assert(count && first + count <= 4 && (!first || noff == 0));
    calls.push_back({cb, point, layout, first, {sets, sets + count}, {offsets, offsets + noff}});
    events.push_back('B');
    auto& now = applied[{cb, point}];
    // The fixture treats different layout identities as incompatible, exercising the conservative reset.
    if (now.layout != layout) now = Applied{}, now.layout = layout;
    std::copy(sets, sets + count, now.sets.begin() + first);
    if (!first) now.offsets.assign(offsets, offsets + noff);
}
uint64_t vk_device() { return 1; }
uint64_t updates = 0, resolves = 0;
void p_vkUpdateDescriptorSets(uint64_t, uint32_t count, const VkWriteDescriptorSet*, uint32_t, const void*) {
    assert(count); ++updates; events.push_back('U');
}
bool gpu_profile_on() { return false; }
void gpu_profile_count(int) {}
uint64_t g_set_generation = 1, g_set_used = 0, g_support_used = 0, g_constants_used = 0;
uint64_t g_handle_hits = 0, g_handle_misses = 0, g_sets_skipped = 0, g_set_hits = 0, g_set_misses = 0;
std::vector<int> g_set_arena;
void handles_reset() {}
std::vector<std::string> logs;
void log(const char* format, ...) {
    char text[1024]; va_list ap; va_start(ap, format); std::vsnprintf(text, sizeof text, format, ap); va_end(ap);
    logs.emplace_back(text);
}
VkPipelineLayout layout() { return 999; }
void p_vkCmdBindPipeline(VkCommandBuffer, VkPipelineBindPoint, VkPipeline) { events.push_back('P'); }
void p_vkCmdSetViewport(VkCommandBuffer, uint32_t, uint32_t, const VkViewport*) {}
void p_vkCmdSetScissor(VkCommandBuffer, uint32_t, uint32_t, const VkRect2D*) {}
void p_vkCmdPushConstants(VkCommandBuffer, VkPipelineLayout, uint32_t, uint32_t, uint32_t, const void*) {
    events.push_back('C');
}
void p_vkCmdDraw(VkCommandBuffer, uint32_t, uint32_t, uint32_t, uint32_t) {}
'''

TESTS = r'''
void issue(VkCommandBuffer cb, VkPipelineBindPoint point, const ProgramLayout& pl, bool write = false) {
    g_sets.writes.assign(write ? 1 : 0, VkWriteDescriptorSet{});
    bind_sets(cb, point, pl);
    const auto& now = applied.at({cb, point});
    assert(now.layout == pl.layout);
    for (uint32_t k = 0; k < 4; ++k)
        if (g_sets.sets[k]) assert(now.sets[k] == g_sets.sets[k]);
}
int main(int argc, char** argv) {
    assert(argc == 2); const std::string name = argv[1];
    ProgramLayout pl{}; pl.layout = 100; pl.dynamic = (1ull << 2) | (1ull << 7);
    g_sets.sets[0] = 10; g_sets.sets[2] = 20;
    g_sets.dynamic = 1ull << 2; g_sets.dynamic_offset[2] = 64;
    constexpr auto graphics = VK_PIPELINE_BIND_POINT_GRAPHICS, compute = VK_PIPELINE_BIND_POINT_COMPUTE;
    if (name == "slow_empty" || name == "slow_all") {
        g_sets.sets[1] = 11; g_sets.sets[3] = 21;
        issue(1, graphics, pl); issue(1, graphics, pl);
        assert(calls.size() == 2 && calls[0].first == 0 && calls[0].sets.size() == 4);
        assert(g_graphics_binds_issued == 2 && g_graphics_binds_skipped == 0 && resolves == 0);
        assert(g_bound_sets.cb == VK_NULL_HANDLE);
        return 0;
    }
    issue(1, graphics, pl);
    assert(calls.size() == 2 && calls[0].first == 0 && calls[1].first == 2);
    assert((calls[0].offsets == std::vector<uint32_t>{64, 0}) && calls[1].offsets.empty());
    if (name == "repeated" || name == "slow_scratch" || name == "slow_handles" || name == "slow_uploads" ||
        name == "set_cache_off") {
        issue(1, graphics, pl);
        assert(calls.size() == 2 && g_graphics_binds_issued == 2 && g_graphics_binds_skipped == 2);
        assert(resolves == (name == "set_cache_off" ? 0 : 2));
    } else if (name == "changed_offsets") {
        g_sets.dynamic_offset[2] = 128;
        issue(1, graphics, pl);
        assert(calls.size() == 3 && calls.back().first == 0);
        assert((calls.back().offsets == std::vector<uint32_t>{128, 0}));
        assert(g_graphics_binds_skipped == 1);
    } else if (name == "sparse_offsets") {
        g_sets.dynamic |= 1ull << 7; g_sets.dynamic_offset[7] = 320;
        issue(1, graphics, pl);
        assert((calls.back().offsets == std::vector<uint32_t>{64, 320}));
        g_sets.dynamic &= ~(1ull << 2);  // The old stored value must be replaced by the unwritten binding's zero.
        issue(1, graphics, pl);
        assert((calls.back().offsets == std::vector<uint32_t>{0, 320}));
        assert(calls.size() == 4 && g_graphics_binds_skipped == 2);
    } else if (name == "changed_set") {
        g_sets.sets[2] = 21;
        issue(1, graphics, pl);
        assert(calls.size() == 3 && calls.back().first == 2 && calls.back().sets[0] == 21);
        assert(calls.back().offsets.empty() && g_graphics_binds_skipped == 1);
    } else if (name == "holes") {
        g_sets.sets[0] = 0; g_sets.sets[3] = 21;
        issue(1, graphics, pl);
        assert(calls.size() == 3 && calls.back().first == 2 && calls.back().sets.size() == 2);
        assert(calls.back().offsets.empty());
        g_sets.sets[0] = 10; g_sets.sets[3] = 0;
        issue(1, graphics, pl);
        assert(calls.size() == 3 && g_graphics_binds_skipped == 2);
    } else if (name == "contiguous_runs") {
        g_sets.sets[1] = 11;
        issue(1, graphics, pl);
        assert(calls.size() == 3 && calls.back().first == 0 && calls.back().sets.size() == 3);
        g_sets.dynamic_offset[2] = 128;
        issue(1, graphics, pl);
        assert(calls.size() == 4 && calls.back().first == 0 && calls.back().sets.size() == 3);
        issue(1, graphics, pl);
        assert(calls.size() == 4 && g_graphics_binds_skipped == 1);
    } else if (name == "layout_roundtrip") {
        pl.layout = 101; issue(1, graphics, pl);
        pl.layout = 100; issue(1, graphics, pl);
        assert(calls.size() == 6 && g_graphics_binds_skipped == 0);
    } else if (name == "new_command_buffer") {
        issue(2, graphics, pl); issue(1, graphics, pl);
        assert(calls.size() == 6 && g_graphics_binds_skipped == 0);
    } else if (name == "new_submit") {
        sets_begin_submit(); applied.clear();
        assert(g_bound_sets.cb == VK_NULL_HANDLE && g_set_generation == 2);
        issue(1, graphics, pl);
        assert(calls.size() == 4 && g_graphics_binds_skipped == 0);
    } else if (name == "compute_interleave") {
        ProgramLayout cp = pl; cp.layout = 300;
        g_sets.sets[0] = 30; g_sets.sets[2] = 40;
        g_sets.dynamic_offset[2] = 192;
        issue(1, compute, cp); issue(1, compute, cp);
        assert(calls.size() == 6);  // Compute remains unconditional, independently of graphics.
        g_sets.sets[0] = 10; g_sets.sets[2] = 20; g_sets.dynamic_offset[2] = 64;
        issue(1, graphics, pl);
        assert(calls.size() == 6 && g_graphics_binds_issued == 2 && g_graphics_binds_skipped == 2);
    } else if (name == "masked_clear") {
        masked_clear_for_test(1);
        issue(1, graphics, pl);
        assert(calls.size() == 2 && g_graphics_binds_skipped == 2);
        assert(std::find(events.begin(), events.end(), 'P') != events.end());
        assert(std::find(events.begin(), events.end(), 'C') != events.end());
    } else if (name == "slow_state") {
        issue(1, graphics, pl); issue(1, graphics, pl);
        assert(calls.size() == 6 && g_graphics_binds_issued == 6 && g_graphics_binds_skipped == 0);
    } else if (name == "update_before_bind") {
        events.clear(); g_sets.sets[0] = 11;
        issue(1, graphics, pl, true);
        assert((events == std::vector<char>{'R', 'U', 'B'}));
        assert(updates == 1 && resolves == 2 && calls.size() == 3 && g_graphics_binds_skipped == 1);
        events.clear(); issue(1, graphics, pl);
        assert((events == std::vector<char>{'R'}));
        assert(resolves == 3 && g_graphics_binds_skipped == 3);
    } else if (name == "counter_log") {
        issue(1, graphics, pl); sets_log();
        assert(logs.back() == "nvn: graphics descriptor binds: 2 runs recorded, 2 already in place");
        assert(g_graphics_binds_issued == 0 && g_graphics_binds_skipped == 0);
        issue(1, graphics, pl);
        assert(calls.size() == 2 && g_graphics_binds_skipped == 2);  // Logging must not invalidate bindings.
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
    source = (nvn / "nvn_sets.cpp").read_text()
    pipeline = (nvn / "nvn_pipeline.h").read_text()
    clear = (nvn / "nvn_mask_clear.cpp").read_text()
    body = function(pipeline, "struct ProgramLayout {") + ";\n"
    body += source[source.index("struct SetWrite {"):source.index("// The set cache (")]
    body += "void resolve_sets(const ProgramLayout&) { ++resolves; events.push_back('R'); }\n"
    for signature in ("bool draw_slow(", "bool set_cache_on(", "void bind_sets(", "void sets_begin_submit(", "void sets_log("):
        body += function(source, signature)
    start = clear.index("    p_vkCmdBindPipeline(cb, VK_PIPELINE_BIND_POINT_GRAPHICS, p);")
    end = clear.index("    return true;", start)
    body += "void masked_clear_for_test(VkCommandBuffer cb) { VkPipeline p = 99; VkViewport vp; VkRect2D rect; float rgba[4] = {};\n"
    body += clear[start:end] + "}\n"
    cases = ("repeated", "changed_offsets", "sparse_offsets", "changed_set", "holes", "contiguous_runs",
             "layout_roundtrip", "new_command_buffer", "new_submit", "compute_interleave", "masked_clear",
             "slow_state", "slow_empty", "slow_all", "slow_scratch", "slow_handles", "slow_uploads",
             "set_cache_off", "update_before_bind", "counter_log")
    with tempfile.TemporaryDirectory(prefix="nvn-descriptor-binds-") as tmp:
        src, exe = Path(tmp) / "test.cpp", Path(tmp) / "test"
        src.write_text(PRELUDE + body + TESTS)
        subprocess.run([os.environ.get("CXX", "c++"), "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                        str(src), "-o", str(exe)], check=True)
        for case in cases:
            env = os.environ.copy()
            env.pop("NX_DRAW_SLOW", None); env.pop("NX_SET_CACHE", None)
            modes = {"slow_state": "s", "slow_empty": "e", "slow_all": "1", "slow_scratch": "m",
                     "slow_handles": "h", "slow_uploads": "u"}
            if case in modes:
                env["NX_DRAW_SLOW"] = modes[case]
            if case == "set_cache_off":
                env["NX_SET_CACHE"] = "0"
            subprocess.run([str(exe), case], env=env, check=True)
            print("PASS", case, flush=True)


if __name__ == "__main__":
    main()
