#!/usr/bin/env python3
"""Compare production GPU-written range queries with their original vector implementation.

Uses synthetic buffers and a traced Vulkan/upload boundary; no device or game data.
The five changed functions are compared against frozen original bodies. Shared
helpers (including adoption and barriers) are extracted from production unchanged.
Allocator counts isolate the actual call, excluding fixture setup and snapshots.
Run with Python 3 and a C++20 compiler.
"""
from pathlib import Path
import os
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]

BASELINE = r'''
std::vector<It> overlapping(const uint8_t* p, uint64_t size) {
    std::vector<It> v;
    It it = g_regions.upper_bound(p);
    if (it != g_regions.begin() && std::prev(it)->first + std::prev(it)->second.size > p) v.push_back(std::prev(it));
    for (; it != g_regions.end() && it->first < p + size; ++it) v.push_back(it);
    return v;
}

It containing(const uint8_t* p, uint64_t size, uint64_t padded, uint64_t align, const std::vector<It>& regions) {
    if (regions.size() != 1) return g_regions.end();
    It it = regions[0];
    uint64_t off = uint64_t(p - it->first);
    if (p < it->first || off + size > it->second.size || off + padded > it->second.cap) return g_regions.end();
    if ((it->second.up.offset + off) % std::clamp<uint64_t>(align, 1, bind_align())) return g_regions.end();
    return it;
}

Upload written_bind(VkCommandBuffer cb, const uint8_t* p, uint64_t size, uint64_t padded) {
    g_binds++;
    std::vector<It> old = overlapping(p, size);
    if (old.empty() && adopt(cb, p, size, padded)) old = overlapping(p, size);  // the last submit's result, on the GPU
    if (It it = containing(p, size, padded, bind_align(), old); it != g_regions.end()) {
        write_after_read(cb);
        g_shared++;
        return at(it, uint64_t(p - it->first));
    }
    // A new range, or one meeting others (or misaligned in its copy): one copy covering all of them, anchored at p.
    const uint8_t* lo = p;
    const uint8_t* hi = p + size;
    for (It it : old) lo = std::min(lo, it->first), hi = std::max(hi, it->first + it->second.size);
    uint64_t n = uint64_t(hi - lo), off = uint64_t(p - lo);
    Region r;
    r.size = n;
    r.cap = std::max(n + kTail, off + padded);
    r.up = alloc_anchored(r.cap, off);
    frame_guest_read(lo, n, kReadWrittenBind);  // deferred write-backs over these bytes land first (nvn_frames.cpp)
    std::memcpy(r.up.ptr, lo, n);
    std::memset(r.up.ptr + n, 0, r.cap - n);
    r.before = alloc_before(r.up.ptr, n);
    for (It it : old)  // their parts: as they were before their own GPU writes
        if (it->second.before)
            std::memcpy(r.before->data() + (it->first - lo), it->second.before->data(), it->second.before->size());
    if (!old.empty()) {
        copy_regions(cb, old, lo, n, r.up);  // dispatch(): no render pass is open
        for (It it : old) g_regions.erase(it);
        g_merged++;
    }
    dedup_invalidate(lo, n);  // copies of these bytes made earlier in the submit are not what later work reads
    It it = g_regions.emplace(lo, r).first;
    return at(it, off);
}

bool written_read(VkCommandBuffer cb, const uint8_t* p, uint64_t size, uint64_t padded, uint64_t align, Upload& out) {
    if (!p || !size || written_separate() || (g_regions.empty() && g_carries.empty())) return false;
    std::vector<It> regions = overlapping(p, size);
    if (regions.empty() && adopt(cb, p, size, padded)) regions = overlapping(p, size);  // the last submit's result
    if (regions.empty()) return false;
    if (It it = containing(p, size, padded, align, regions); it != g_regions.end()) {
        g_shared++, g_read = true;
        out = at(it, uint64_t(p - it->first));
        return true;
    }
    // Partly written, or not bindable in place: a copy of its own, the written parts copied in on the GPU. This is
    // what the range holds at this point of the submit (later dispatches do not change it).
    draw_end_rendering(cb, 2);
    out = upload_alloc(std::max(padded, size), std::max<uint64_t>(align, 16));
    // Only the bytes no region covers come from the guest: deferred write-backs over the rest need not land first
    // (their region copies replace them below). NieR's particle buffers: a wait for the last frame's GPU on every
    // composed read, ~29 ms a frame on the Adreno 610 in flight (PROGRESO 28).
    const uint8_t* gap = p;
    for (It it : regions) {
        if (it->first > gap) frame_guest_read(gap, uint64_t(it->first - gap), kReadWritten);
        gap = std::max(gap, it->first + it->second.size);
    }
    if (gap < p + size) frame_guest_read(gap, uint64_t(p + size - gap), kReadWritten);
    std::memcpy(out.ptr, p, size);
    if (padded > size) std::memset(out.ptr + size, 0, padded - size);
    copy_regions(cb, regions, p, size, out);
    g_composed++;
    return true;
}

bool written_overlaps(const uint8_t* p, uint64_t size) {
    return p && size && !g_regions.empty() && !overlapping(p, size).empty();
}
'''

PRELUDE = r'''
#include <algorithm>
#include <array>
#include <cassert>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <iterator>
#include <map>
#include <memory>
#include <new>
#include <string>
#include <vector>

static bool track_allocations = false;
static uint64_t allocation_count = 0;
[[gnu::noinline]] void* operator new(std::size_t n) {
    if (track_allocations) ++allocation_count;
    if (void* p = std::malloc(n ? n : 1)) return p;
    throw std::bad_alloc();
}
[[gnu::noinline]] void operator delete(void* p) noexcept { std::free(p); }
[[gnu::noinline]] void operator delete(void* p, std::size_t) noexcept { std::free(p); }
using VkBuffer = uint64_t;
using VkCommandBuffer = uint64_t;
constexpr uint32_t VK_STRUCTURE_TYPE_MEMORY_BARRIER = 1;
constexpr uint32_t VK_ACCESS_TRANSFER_WRITE_BIT = 1, VK_ACCESS_TRANSFER_READ_BIT = 2;
constexpr uint32_t VK_ACCESS_MEMORY_READ_BIT = 4, VK_ACCESS_MEMORY_WRITE_BIT = 8;
constexpr uint32_t VK_PIPELINE_STAGE_TRANSFER_BIT = 1, VK_PIPELINE_STAGE_ALL_COMMANDS_BIT = 2;
constexpr uint32_t VK_PIPELINE_STAGE_COMPUTE_SHADER_BIT = 4;
struct VkMemoryBarrier { uint32_t type, srcAccessMask = 0, dstAccessMask = 0; };
struct VkBufferCopy { uint64_t srcOffset, dstOffset, size; };
struct Upload { VkBuffer buffer = 0; uint64_t offset = 0; uint8_t* ptr = nullptr; };
struct WriteBackLink {
    std::shared_ptr<std::vector<uint8_t>> before, expect;
};
enum { kReadWrittenBind = 1, kReadWritten = 2 };
struct Event {
    uint64_t kind = 0, a = 0, b = 0, c = 0, d = 0, e = 0;
    bool operator==(const Event&) const = default;
};
struct Runtime {
    std::array<uint8_t, 4096> guest{}, arena{};
    std::array<uint8_t, 1 << 18> upload{};
    std::array<Event, 256> events{};
    size_t event_count = 0;
    uint64_t cursor = 8192;
    bool pending = true, separate = false;
    void event(Event e) { assert(event_count < events.size()); events[event_count++] = e; }
    uint64_t guest_offset(const uint8_t* p) const { return uint64_t(p - guest.data()); }
    uint8_t* buffer(uint64_t id) { assert(id == 1 || id == 2); return id == 1 ? upload.data() : arena.data(); }
};
static Runtime* active = nullptr;
Upload upload_alloc(uint64_t bytes, uint64_t align) {
    const uint64_t offset = (active->cursor + align - 1) / align * align;
    assert(offset + bytes <= active->upload.size());
    active->cursor = offset + bytes;
    active->event({1, bytes, align, offset});
    return {1, offset, active->upload.data() + offset};
}
void frame_guest_read(const uint8_t* p, uint64_t n, int kind) {
    active->event({2, active->guest_offset(p), n, uint64_t(kind)});
}
bool frame_write_back_pending(const uint8_t* p, uint64_t n) {
    active->event({3, active->guest_offset(p), n});
    return active->pending;
}
void dedup_invalidate(const uint8_t* p, uint64_t n) { active->event({4, active->guest_offset(p), n}); }
void draw_end_rendering(VkCommandBuffer, int why) { active->event({5, uint64_t(why)}); }
void p_vkCmdCopyBuffer(VkCommandBuffer, VkBuffer src, VkBuffer dst, uint32_t count, const VkBufferCopy* copy) {
    for (uint32_t i = 0; i < count; ++i) {
        active->event({6, src, dst, copy[i].srcOffset, copy[i].dstOffset, copy[i].size});
        std::memmove(active->buffer(dst) + copy[i].dstOffset, active->buffer(src) + copy[i].srcOffset, copy[i].size);
    }
}
void p_vkCmdPipelineBarrier(VkCommandBuffer, uint32_t src, uint32_t dst, uint32_t, uint32_t n,
                            const VkMemoryBarrier* barrier, uint32_t, const void*, uint32_t, const void*) {
    active->event({7, src, dst, n, n ? barrier->srcAccessMask : 0, n ? barrier->dstAccessMask : 0});
}
std::shared_ptr<std::vector<uint8_t>> alloc_before(const uint8_t* p, uint64_t n) {
    return std::make_shared<std::vector<uint8_t>>(p, p + n);
}
uint64_t bind_align() { return 256; }
bool written_separate() { return active->separate; }
'''

STATE = r'''
constexpr uint64_t kAlign = 256, kTail = 0x10000 + 16;
struct Region {
    uint64_t size = 0, cap = 0;
    Upload up;
    std::shared_ptr<std::vector<uint8_t>> before, expect;
    std::shared_ptr<WriteBackLink> link;
};
using Regions = std::map<const uint8_t*, Region>;
using It = Regions::iterator;
Regions g_regions;
bool g_read = false;
uint64_t g_binds = 0, g_shared = 0, g_merged = 0, g_composed = 0, g_adopted = 0, g_adopt_cpu = 0;
struct Carry {
    uint64_t size = 0, offset = 0;
    std::shared_ptr<std::vector<uint8_t>> expect;
    std::shared_ptr<WriteBackLink> link;
};
std::map<const uint8_t*, Carry> g_carries;
VkBuffer g_arena = 2;
'''

TESTS = r'''

struct Case {
    const char* name;
    char operation;
    uint64_t at, size, padded, align;
    bool empty_map = false, carry = false, changed = false, pending = true, separate = false, read_before = false;
    bool allocation_free = false;
};
struct RegionResult {
    uint64_t at, size, cap, buffer, offset;
    std::vector<uint8_t> before, expect;
    bool operator==(const RegionResult&) const = default;
};
struct Result {
    bool ok = false, read = false;
    uint64_t buffer = 0, offset = 0, pointer_offset = 0, binds = 0, shared = 0, merged = 0, composed = 0;
    uint64_t adopted = 0, adopt_cpu = 0, allocations = 0;
    std::vector<Event> events;
    std::vector<uint8_t> upload, carry_before, carry_expect;
    std::vector<RegionResult> regions;
};
template <class I> static Result run(const Case& c) {
    Runtime rt;
    active = &rt;
    for (size_t i = 0; i < rt.guest.size(); ++i) rt.guest[i] = uint8_t(i * 7 + 3), rt.arena[i] = uint8_t(i * 11 + 29);
    rt.upload.fill(0xcd);
    rt.pending = c.pending; rt.separate = c.separate;
    I::regions().clear(); I::carries().clear(); I::reset(c.read_before);
    auto seed = [&](uint64_t lo, uint64_t size, uint64_t offset) {
        typename I::Region region;
        region.size = size; region.cap = size + 64;
        region.up = {1, offset, rt.upload.data() + offset};
        region.before = std::make_shared<std::vector<uint8_t>>(rt.guest.data() + lo, rt.guest.data() + lo + size);
        for (uint64_t k = 0; k < region.cap; ++k) region.up.ptr[k] = uint8_t(k * 13 + lo + 17);
        I::regions().emplace(rt.guest.data() + lo, std::move(region));
    };
    if (!c.empty_map) { seed(256, 128, 512); seed(512, 96, 1024); }
    std::shared_ptr<WriteBackLink> carry_link;
    if (c.carry) {
        typename I::Carry carry;
        carry.size = 96; carry.offset = 0;
        carry.expect = std::make_shared<std::vector<uint8_t>>(rt.guest.data() + 768, rt.guest.data() + 864);
        carry.link = carry_link = std::make_shared<WriteBackLink>();
        I::carries().emplace(rt.guest.data() + 768, std::move(carry));
        if (c.changed) rt.guest[768] ^= 1;
    }
    const uint8_t* p = c.at == UINT64_MAX ? nullptr : rt.guest.data() + c.at;
    Upload output;
    Result result;
    allocation_count = 0; track_allocations = true;
    if (c.operation == 'r') result.ok = I::read(p, c.size, c.padded, c.align, output);
    else if (c.operation == 'b') { output = I::bind(p, c.size, c.padded); result.ok = true; }
    else if (c.operation == 'o') result.ok = I::overlaps(p, c.size);
    else { assert(c.operation == 'a'); result.ok = I::adopt(p, c.size); }
    track_allocations = false;
    result.allocations = allocation_count;
    result.buffer = output.buffer; result.offset = output.offset;
    result.pointer_offset = output.ptr ? uint64_t(output.ptr - rt.upload.data()) : UINT64_MAX;
    assert(!output.ptr || (output.buffer == 1 && result.pointer_offset == output.offset));
    I::counts(result);
    result.events.assign(rt.events.begin(), rt.events.begin() + rt.event_count);
    result.upload.assign(rt.upload.begin(), rt.upload.end());
    for (const auto& [p, r] : I::regions()) {
        assert(r.up.ptr == rt.upload.data() + r.up.offset);
        result.regions.push_back({rt.guest_offset(p), r.size, r.cap, r.up.buffer, r.up.offset,
            r.before ? *r.before : std::vector<uint8_t>{}, r.expect ? *r.expect : std::vector<uint8_t>{}});
    }
    if (carry_link) {
        if (carry_link->before) result.carry_before = *carry_link->before;
        if (carry_link->expect) result.carry_expect = *carry_link->expect;
    }
    I::regions().clear(); I::carries().clear();
    active = nullptr;
    return result;
}
static void equivalent(const Result& a, const Result& b) {
    assert(a.ok == b.ok && a.read == b.read && a.buffer == b.buffer && a.offset == b.offset && a.pointer_offset == b.pointer_offset);
    assert(a.binds == b.binds && a.shared == b.shared && a.merged == b.merged && a.composed == b.composed);
    assert(a.adopted == b.adopted && a.adopt_cpu == b.adopt_cpu);
    assert(a.events == b.events && a.upload == b.upload && a.regions == b.regions);
    assert(a.carry_before == b.carry_before && a.carry_expect == b.carry_expect);
}
'''

ADAPTER = r'''

struct @CLASS@ {
    using Region = @NS@::Region;
    using Carry = @NS@::Carry;
    static auto& regions() { return @NS@::g_regions; }
    static auto& carries() { return @NS@::g_carries; }
    static void reset(bool read) {
        @NS@::g_read = read;
        @NS@::g_binds = @NS@::g_shared = @NS@::g_merged = @NS@::g_composed = @NS@::g_adopted = @NS@::g_adopt_cpu = 0;
    }
    static bool read(const uint8_t* p, uint64_t size, uint64_t padded, uint64_t align, Upload& out) {
        return @NS@::written_read(1, p, size, padded, align, out);
    }
    static Upload bind(const uint8_t* p, uint64_t size, uint64_t padded) { return @NS@::written_bind(1, p, size, padded); }
    static bool overlaps(const uint8_t* p, uint64_t size) { return @NS@::written_overlaps(p, size); }
    static bool adopt(const uint8_t* p, uint64_t size) { return @NS@::written_adopt(1, p, size); }
    static void counts(Result& r) {
        r.read = @NS@::g_read; r.binds = @NS@::g_binds; r.shared = @NS@::g_shared;
        r.merged = @NS@::g_merged; r.composed = @NS@::g_composed;
        r.adopted = @NS@::g_adopted; r.adopt_cpu = @NS@::g_adopt_cpu;
    }
};
'''

MAIN = r'''

int main() {
    const Case cases[] = {
        {"contained_read", 'r', 272, 32, 48, 16, false, false, false, true, false, false, true},
        {"contained_bind", 'b', 256, 64, 64, 256, false, false, false, true, false, false, true},
        {"write_after_read", 'b', 256, 64, 64, 256, false, false, false, true, false, true, true},
        {"boolean_inside", 'o', 272, 16, 16, 1, false, false, false, true, false, false, true},
        {"boolean_multiple", 'o', 300, 300, 300, 1, false, false, false, true, false, false, true},
        {"boolean_adjacent", 'o', 384, 128, 128, 1},
        {"read_exact_end", 'r', 368, 16, 16, 16, false, false, false, true, false, false, true},
        {"read_alignment_zero", 'r', 257, 16, 16, 0, false, false, false, true, false, false, true},
        {"read_alignment_clamped", 'r', 256, 64, 64, 512, false, false, false, true, false, false, true},
        {"read_padding_rejected", 'r', 352, 16, 128, 16},
        {"read_alignment_rejected", 'r', 272, 32, 32, 256},
        {"read_prefix_gap", 'r', 240, 64, 64, 16},
        {"read_suffix_gap", 'r', 352, 64, 64, 16},
        {"read_multiple_regions", 'r', 300, 300, 320, 16},
        {"read_before_map", 'r', 32, 64, 64, 16},
        {"read_after_map", 'r', 1024, 64, 64, 16},
        {"read_empty_map", 'r', 256, 64, 64, 16, true},
        {"read_separate", 'r', 256, 64, 64, 16, false, false, false, true, true},
        {"read_null", 'r', UINT64_MAX, 64, 64, 16},
        {"read_zero", 'r', 256, 0, 0, 16},
        {"boolean_zero", 'o', 256, 0, 0, 16},
        {"boolean_null", 'o', UINT64_MAX, 64, 64, 16},
        {"bind_zero_contained", 'b', 256, 0, 0, 256, false, false, false, true, false, false, true},
        {"bind_zero_interior", 'b', 272, 0, 0, 256},
        {"bind_zero_at_end", 'b', 384, 0, 0, 256},
        {"bind_new", 'b', 1024, 64, 64, 256},
        {"bind_merge", 'b', 300, 300, 320, 256},
        {"bind_alignment_rejected", 'b', 272, 32, 32, 256},
        {"bind_padding_rejected", 'b', 256, 64, 256, 256},
        {"carry_read", 'r', 784, 32, 64, 16, false, true},
        {"carry_bind", 'b', 784, 32, 64, 256, false, true},
        {"carry_explicit", 'a', 784, 32, 32, 256, false, true},
        {"carry_cpu_changed", 'r', 784, 32, 64, 16, false, true, true},
        {"carry_not_pending", 'r', 784, 32, 64, 16, false, true, false, false},
        {"carry_not_covering", 'r', 752, 64, 64, 16, false, true},
        {"explicit_adopt_overlap", 'a', 272, 32, 32, 16, false, true},
    };
    for (const Case& c : cases) {
        const Result old = run<Baseline>(c), now = run<Current>(c);
        equivalent(old, now);
        if (c.allocation_free) { assert(old.allocations > 0); assert(now.allocations == 0); }
        std::printf("PASS %s (allocations %llu -> %llu)\n", c.name,
                    (unsigned long long)old.allocations, (unsigned long long)now.allocations);
    }
    // Full membership comparison, including zero-size points and every boundary around both disjoint regions.
    Runtime rt; active = &rt;
    for (const auto& item : {std::pair{256u, 128u}, std::pair{512u, 96u}}) {
        baseline::Region a; a.size = item.second; baseline::g_regions.emplace(rt.guest.data() + item.first, a);
        current::Region b; b.size = item.second; current::g_regions.emplace(rt.guest.data() + item.first, b);
    }
    uint64_t queries = 0;
    for (uint64_t at = 0; at <= 1024; ++at) {
        for (uint64_t size : {0u, 1u, 16u, 31u, 32u, 64u, 127u, 128u, 129u, 256u, 512u}) {
            auto old = baseline::overlapping(rt.guest.data() + at, size);
            auto now = current::overlapping(rt.guest.data() + at, size);
            assert(old.size() == now.size());
            for (size_t i = 0; i < old.size(); ++i) assert(old[i]->first == now[i]->first);
            ++queries;
        }
    }
    baseline::g_regions.clear(); current::g_regions.clear(); active = nullptr;
    std::printf("PASS %llu overlap queries; production side effects, bytes and allocation checks\n", (unsigned long long)queries);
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
    source = (ROOT / "runtime/src/nvn/nvn_written.cpp").read_text()
    shared_signatures = ("Upload alloc_anchored(", "void copy_regions(", "void write_after_read(", "Upload at(", "bool adopt(")
    shared = "\n".join(function(source, name) for name in shared_signatures)
    declarations = "std::vector<It> overlapping(const uint8_t*, uint64_t);\n"
    baseline = "namespace baseline {\n" + STATE + declarations + shared + BASELINE
    baseline += function(source, "bool written_adopt(") + "}\n"
    a, b = source.index("struct RegionRange {"), source.index("// `bytes` of upload memory")
    current = "namespace current {\n" + STATE + source[a:b] + shared
    for name in ("It containing(", "Upload written_bind(", "bool written_read(", "bool written_overlaps(", "bool written_adopt("):
        current += function(source, name)
    current += "}\n"
    text = PRELUDE + baseline + current + TESTS
    text += ADAPTER.replace("@CLASS@", "Baseline").replace("@NS@", "baseline")
    text += ADAPTER.replace("@CLASS@", "Current").replace("@NS@", "current") + MAIN
    with tempfile.TemporaryDirectory(prefix="nvn-written-query-") as tmp:
        cpp, exe = Path(tmp) / "test.cpp", Path(tmp) / "test"
        cpp.write_text(text)
        subprocess.run([os.environ.get("CXX", "c++"), "-std=c++20", "-O2", "-Wall", "-Wextra", "-Werror",
                        str(cpp), "-o", str(exe)], check=True)
        subprocess.run([str(exe)], check=True)


if __name__ == "__main__":
    main()
