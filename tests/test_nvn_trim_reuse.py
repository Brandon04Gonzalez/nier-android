#!/usr/bin/env python3
"""Exercise production trimmed-vertex/dedup code with a bounded host upload ring.

No game data or GPU is needed. These are byte/reuse/invalidation checks, not an
FPS benchmark. Run with Python 3 and a C++17 compiler.
"""
from pathlib import Path
import os
import re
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
#include <map>
#include <string>
#include <unordered_map>
#include <vector>
#include "nvn_index_bounds.h"

using VkBuffer = uint64_t;
using VkCommandBuffer = uint64_t;
using VkIndexType = uint32_t;
constexpr VkIndexType VK_INDEX_TYPE_UINT8_EXT = 0, VK_INDEX_TYPE_UINT16 = 1;
constexpr VkBuffer kRing = 888888, kCached = 777778, kWritten = 777777;
static std::vector<uint8_t> ring(1 << 20, 0xcd), cached(1 << 16, 0xcd);
static uint64_t next_offset = 0, clocks = 0, reads = 0, cache_calls = 0, written_reads = 0;
static std::vector<std::pair<uint64_t, uint64_t>> allocations;
static bool return_cache = false, gpu_written = false;
static size_t reset_on_allocation = 0;
static uint8_t* pending = nullptr;

namespace nx::plat { uint64_t monotonic_ns() { return ++clocks; } }
namespace nx::nvn {
uint64_t hash_memory(const uint8_t*, uint64_t) { return 123; }
void log(const char*, ...) {}
enum { kReadDedup, kReadVertex };
void frame_guest_read(const uint8_t*, uint64_t, int) {
    ++reads;
    if (pending) { *pending = 19; pending = nullptr; }
}
const uint8_t* guest_bytes(uint64_t address) { return reinterpret_cast<const uint8_t*>(address); }
uint32_t index_size(uint32_t type) { return type == 0 ? 1 : type == 1 ? 2 : 4; }
VkIndexType vk_index_type(uint32_t type) { return type; }
uint32_t vk_vertex_format(uint32_t format) { return format; }
uint32_t vk_block_bytes(uint32_t) { return 4; }
namespace replay {
struct Upload { VkBuffer buffer = 0; uint64_t offset = 0; uint8_t* ptr = nullptr; };
enum UploadKind : uint8_t { kUploadOther, kUploadVertex, kUploadIndex, kUploadBlock, kUploadKinds };
extern UploadKind g_upload_kind;
Upload dedup_upload(const uint8_t*, uint64_t, uint64_t, uint64_t, bool persistent = true);
void dedup_reset();
Upload upload_alloc(uint64_t bytes, uint64_t align) {
    if (reset_on_allocation && allocations.size() + 1 == reset_on_allocation) dedup_reset();
    uint64_t at = (next_offset + align - 1) & ~(align - 1);
    assert(at + bytes <= ring.size());
    allocations.push_back({at, bytes});
    next_offset = at + bytes;
    return {kRing, at, ring.data() + at};
}
Upload upload(const void* p, uint64_t size, uint64_t align) {
    Upload u = upload_alloc(size, align);
    std::memcpy(u.ptr, p, size);
    return u;
}
bool cache_upload(const uint8_t* p, uint64_t size, uint64_t padded, uint64_t, Upload& u) {
    ++cache_calls;
    if (!return_cache) return false;
    assert(padded <= cached.size());
    std::memcpy(cached.data(), p, size);
    std::memset(cached.data() + size, 0, padded - size);
    u = {kCached, 0, cached.data()};
    return true;
}
struct Range { uint64_t address = 0, size = 0; };
struct VertexAttrib { uint32_t stream = 0, offset = 0, format = 0; };
struct VertexStream { uint32_t stride = 0, divisor = 0; };
struct ShaderIo { uint32_t location = 0; };
struct ShaderInfo {
    std::string hash;
    struct { std::vector<ShaderIo> inputs; } refl;
};
struct Cmd {
    enum Op { DrawArrays, DrawElements } op = DrawArrays;
    std::array<int32_t, 4> i{};
    std::array<uint64_t, 2> a{};
    uint32_t mask = 0;
};
struct {
    std::array<Range, 15> vertex_buffers{};
    std::vector<VertexAttrib> attribs;
    std::vector<VertexStream> streams;
} g_state;
struct DrawInputs {
    Upload vertex[15], index;
    uint32_t used = 0;
    VkIndexType index_type = 0;
};
bool g_draw_untrimmed = false;
bool written_overlaps(const uint8_t*, uint64_t) { return gpu_written; }
bool written_read(VkCommandBuffer, const uint8_t* p, uint64_t, uint64_t, uint64_t, Upload& u) {
    ++written_reads;
    if (!gpu_written) return false;
    u = {kWritten, 0, const_cast<uint8_t*>(p)};
    return true;
}
}
}
'''

TESTS = r'''
using namespace nx::nvn::replay;
static uint64_t padded(uint64_t n) { return (n + 15) & ~15ull; }
static void expect_bytes(const Upload& u, const std::vector<uint8_t>& v, uint64_t from, uint64_t end) {
    assert(u.buffer == kRing);
    assert(u.ptr == ring.data() + u.offset);
    assert(std::memcmp(u.ptr + from, v.data() + from, end - from) == 0);
    for (uint64_t k = end; k < from + padded(end - from); ++k) assert(u.ptr[k] == 0);
}
int main(int argc, char** argv) {
    assert(argc == 2);
    const std::string name = argv[1];
    unsetenv("NX_NO_DEDUP"); unsetenv("NX_UPLOAD_STATS"); unsetenv("NX_LOG_BIG_VERTEX"); unsetenv("NX_VERTEX_TRIM");
    if (name == "no_dedup") setenv("NX_NO_DEDUP", "1", 1);
    std::vector<uint8_t> v(1 << 16);
    for (size_t i = 0; i < v.size(); ++i) v[i] = uint8_t(i * 7 + 3);
    constexpr uint64_t from = 8192, size = 4097, end = from + size;
    g_upload_kind = kUploadVertex;
    if (name == "repeat_front" || name == "repeat_map" || name == "padding") {
        const auto first = dedup_vertex_range(v.data(), from, end);
        expect_bytes(first, v, from, end);
        assert(allocations.size() == 2 && allocations[0].second == padded(size));
        assert(allocations[1].second == from + padded(size));
        // The unusable first allocation was reserved, but never copied or zeroed.
        for (uint64_t k = 0; k < padded(size); ++k) assert(ring[k] == 0xcd);
        assert(g_trim.copied == size && g_trim.fallback_copied == size && g_copied == padded(size));
        assert(g_trim.prefix_requested == from + padded(size) && g_trim.discarded_probes == padded(size));
        assert(g_trim.fallbacks == 1 && g_trim.fallback_copy_ns == 1 && clocks == 2);
        if (name == "repeat_map") front_of(v.data() + from).generation = 0;
        for (int i = 0; i < 5; ++i) {
            auto repeat = dedup_vertex_range(v.data(), from, end);
            assert(repeat.buffer == first.buffer && repeat.offset == first.offset && repeat.ptr == first.ptr);
        }
        assert(allocations.size() == 2 && g_trim.reused == 5 && g_trim.fallbacks == 1);
        assert(g_trim.copied == size && clocks == 2 && cache_calls == 0);
        // Cache stores the actual copied subrange, not the rebased vertex binding.
        const auto plain = dedup_upload(v.data() + from, size, padded(size), 16, false);
        assert(plain.offset == first.offset + from && plain.ptr == first.ptr + from);
        assert(allocations.size() == 2);
    } else if (name == "invalidation") {
        auto first = dedup_vertex_range(v.data(), from, end);
        uint8_t old = first.ptr[from + 33];
        v[from + 33] ^= 1;
        dedup_invalidate(v.data() + from + 33, 1);
        auto fresh = dedup_vertex_range(v.data(), from, end);
        expect_bytes(fresh, v, from, end);
        assert(fresh.ptr != first.ptr && first.ptr[from + 33] == old);
        assert(allocations.size() == 3 && g_trim.copied == 2 * size && g_trim.fallbacks == 1);
        auto repeat = dedup_vertex_range(v.data(), from, end);
        assert(repeat.offset == fresh.offset && allocations.size() == 3);
    } else if (name == "min_offset") {
        auto low = dedup_upload(v.data() + from, size, padded(size), 16, false);
        assert(low.offset < from);
        auto fixed = dedup_vertex_range(v.data(), from, end);
        expect_bytes(fixed, v, from, end);
        assert(fixed.ptr + from != low.ptr && allocations.size() == 3);
        auto hit = dedup_vertex_range(v.data(), from, end);
        assert(hit.offset == fixed.offset && allocations.size() == 3 && g_trim.reused == 1);
    } else if (name == "no_prefix") {
        next_offset = 65536;
        auto first = dedup_vertex_range(v.data(), from, end);
        expect_bytes(first, v, from, end);
        assert(allocations.size() == 1 && allocations[0].second == padded(size));
        assert(first.offset == 65536 - from && g_trim.fallbacks == 0 && clocks == 0);
        auto hit = dedup_vertex_range(v.data(), from, end);
        assert(hit.ptr == first.ptr && allocations.size() == 1);
    } else if (name == "from_zero") {
        auto first = dedup_vertex_range(v.data(), 0, 19);
        expect_bytes(first, v, 0, 19);
        assert(first.offset == 0 && allocations.size() == 1 && allocations[0].second == 32);
        assert(g_trim.fallbacks == 0 && cache_calls == 0);
    } else if (name == "persistent_excluded") {
        return_cache = true;
        auto entry = dedup_upload(v.data() + from, size, padded(size), 16, true);
        assert(entry.buffer == kCached);
        auto fixed = dedup_vertex_range(v.data(), from, end);
        expect_bytes(fixed, v, from, end);
        assert(cache_calls == 1 && allocations.size() == 2 && g_trim.fallbacks == 1);
    } else if (name == "no_dedup") {
        auto first = dedup_vertex_range(v.data(), from, end);
        v[from] ^= 1;
        auto fresh = dedup_vertex_range(v.data(), from, end);
        expect_bytes(fresh, v, from, end);
        assert(fresh.ptr != first.ptr && first.ptr[from] != v[from]);
        assert(allocations.size() == 3 && g_trim.reused == 0 && g_trim.copied == 2 * size);
    } else if (name == "reset") {
        auto first = dedup_vertex_range(v.data(), from, end);
        dedup_reset();
        v[from] ^= 1;
        auto fresh = dedup_vertex_range(v.data(), from, end);
        expect_bytes(fresh, v, from, end);
        assert(fresh.ptr != first.ptr && allocations.size() == 3 && g_trim.reused == 0);
    } else if (name == "allocation_reset") {
        reset_on_allocation = 2;  // allocator reclaim can invalidate same-submit entries
        auto first = dedup_vertex_range(v.data(), from, end);
        auto hit = dedup_vertex_range(v.data(), from, end);
        expect_bytes(hit, v, from, end);
        assert(hit.ptr == first.ptr && allocations.size() == 2 && g_trim.reused == 1);
    } else if (name == "pending_writeback") {
        pending = v.data() + from;
        auto first = dedup_vertex_range(v.data(), from, end);
        expect_bytes(first, v, from, end);
        assert(pending == nullptr && first.ptr[from] == 19 && reads == 1);
    } else if (name == "draw_cpu" || name == "draw_gpu_written") {
        g_state.vertex_buffers[0] = {uint64_t(v.data()), v.size()};
        g_state.attribs = {{0, 0, 1}}; g_state.streams = {{16, 0}};
        ShaderInfo vs; vs.refl.inputs = {{0}};
        Cmd cmd; cmd.op = Cmd::DrawArrays; cmd.i = {512, 3, 0, 1};
        DrawInputs a{}, b{};
        gpu_written = name == "draw_gpu_written";
        assert(draw_inputs(1, &vs, false, cmd, a));
        assert(draw_inputs(1, &vs, false, cmd, b));
        if (gpu_written) {
            assert(a.vertex[0].buffer == kWritten && b.vertex[0].buffer == kWritten);
            assert(allocations.empty() && g_trim.calls == 0 && cache_calls == 0 && written_reads == 2);
        } else {
            expect_bytes(a.vertex[0], v, 8192, 8228);
            assert(a.vertex[0].ptr == b.vertex[0].ptr && allocations.size() == 2);
            assert(g_trim.calls == 2 && g_trim.reused == 1 && g_trim.fallbacks == 1);
        }
        assert(g_upload_kind == kUploadOther);
    } else {
        assert(false);
    }
    return 0;
}
'''


def function(source, signature):
    start = source.index(signature)
    brace = source.index("{", start)
    depth = 1
    end = brace + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end] + "\n"


def main():
    nvn = ROOT / "runtime/src/nvn"
    dedup = (nvn / "nvn_dedup.cpp").read_text()
    dedup = dedup[:dedup.index("// c[0], the NVN driver's constants")]
    dedup = re.sub(r"^#include.*$", "", dedup, flags=re.MULTILINE)
    dedup += "\n}  // namespace nx::nvn::replay\n"
    written = (nvn / "nvn_written.cpp").read_text()
    trim = "\nnamespace nx::nvn::replay {\n"
    for signature in ("Upload read_upload(", "static bool fetched_range(", "bool draw_inputs("):
        trim += function(written, signature)
    trim += "}\n"
    cases = ("repeat_front", "repeat_map", "padding", "invalidation", "min_offset", "no_prefix",
             "from_zero", "persistent_excluded", "no_dedup", "reset", "allocation_reset",
             "pending_writeback", "draw_cpu", "draw_gpu_written")
    with tempfile.TemporaryDirectory(prefix="nvn-trim-reuse-") as tmp:
        src, exe = Path(tmp) / "test.cpp", Path(tmp) / "test"
        src.write_text(PRELUDE + dedup + trim + TESTS)
        subprocess.run([os.environ.get("CXX", "c++"), "-std=c++17", "-O2", "-Wall", "-Wextra", "-Werror",
                        "-I", str(nvn), str(src), "-o", str(exe)], check=True)
        for case in cases:
            subprocess.run([str(exe), case], check=True)
            print("PASS", case, flush=True)


if __name__ == "__main__":
    main()
