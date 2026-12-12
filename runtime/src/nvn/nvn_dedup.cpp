// Per-submit upload reuse (docs/nvn/DEBUG.md #30). A draw's buffers are copied from guest memory into the upload
// ring when it is replayed; the same camera block, scene constants and vertex buffers were copied again for every
// draw that bound them (~130 KB per draw, 50-70 MB per frame). Within one submit guest memory only changes through
// inline uniform updates (UpdateUniformBuffer, which invalidates what it overlaps) and compute results (ranges a
// dispatch writes are read from their written copy, nvn_written.cpp, and invalidated here): a copy made once can
// serve every later draw of the submit that binds the same bytes.
#include <algorithm>
#include <array>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <map>
#include <unordered_map>
#include <vector>

#include "nvn_draw_state.h"
#include "platform.h"

namespace nx::nvn {
uint64_t hash_memory(const uint8_t* p, uint64_t size);  // nvn_sampler.cpp
}

namespace nx::nvn::replay {

namespace {

struct Entry {
    uint64_t size = 0, padded = 0;
    Upload upload;
    bool persistent = false;  // trimmed vertex bindings may only reuse copies in the upload ring
};
// By host address; several sizes of one address are rare, so the latest one is kept.
std::map<const uint8_t*, Entry> g_copies;
uint64_t g_saved = 0, g_copied = 0;
struct TrimStats {
    uint64_t calls = 0, reused = 0, copied = 0, fallbacks = 0;
    uint64_t fallback_copied = 0, prefix_requested = 0, discarded_probes = 0, fallback_copy_ns = 0;
} g_trim;

// In front of the map (a tree walk per bound buffer of every draw, and most are hits): a slot per address hash with a
// copy of that address's entry in g_copies. A slot of the current generation always equals the map's entry: both are
// written together, dedup_invalidate clears the slot of each entry it erases, dedup_reset starts a new generation.
struct Front {
    const uint8_t* p = nullptr;
    uint64_t generation = 0;
    Entry entry;
};
Front g_front[1024];
uint64_t g_generation = 1;
Front& front_of(const uint8_t* p) { return g_front[(uintptr_t(p) >> 4 ^ uintptr_t(p) >> 14) & 1023]; }

// NX_UPLOAD_STATS: bytes copied per kind, and of those the bytes equal to the last copy of the same address and size.
struct KindStats {
    uint64_t copies = 0, bytes = 0, same = 0;
};
KindStats g_kind[kUploadKinds];
std::unordered_map<const uint8_t*, std::pair<uint64_t, uint64_t>> g_last_hash;  // address -> (size, hash)
struct VertexSource {
    uint64_t bytes = 0, copies = 0, size = 0;
};
std::unordered_map<const uint8_t*, VertexSource> g_vertex_by_addr;

bool upload_stats_on() {
    static const bool on = std::getenv("NX_UPLOAD_STATS") != nullptr;
    return on;
}

void count_copy(const uint8_t* p, uint64_t size) {
    KindStats& k = g_kind[g_upload_kind < kUploadKinds ? g_upload_kind : kUploadOther];
    k.copies++, k.bytes += size;
    const uint64_t h = hash_memory(p, size);
    auto& last = g_last_hash[p];
    if (last.first == size && last.second == h) k.same += size;
    last = {size, h};
    if (g_upload_kind == kUploadVertex) {  // which vertex buffers the bytes come from (top list in dedup_log)
        auto& v = g_vertex_by_addr[p];
        v.bytes += size, v.copies++, v.size = size;
    }
}

}  // namespace

UploadKind g_upload_kind = kUploadOther;

static Upload dedup_upload_impl(const uint8_t* p, uint64_t size, uint64_t padded, uint64_t align,
                                bool persistent, uint64_t required_offset, bool trimmed) {
    if (trimmed) g_trim.calls++;
    if (!p || !size) {
        Upload u = upload_alloc(padded, align);
        std::memset(u.ptr, 0, padded);
        return u;
    }
    frame_guest_read(p, size, kReadDedup);  // deferred write-backs over these bytes land first (nvn_frames.cpp)
    static const bool off = std::getenv("NX_NO_DEDUP") != nullptr;  // bisecting: a fresh copy every time
    Front& f = front_of(p);
    const Entry* e = nullptr;
    if (!off && f.generation == g_generation && f.p == p) {
        e = &f.entry;  // the map's entry for p
    } else if (auto it = off ? g_copies.end() : g_copies.find(p); it != g_copies.end()) {
        f = {p, g_generation, it->second};
        e = &f.entry;
    }
    if (e && (persistent || !e->persistent) && e->size == size && e->padded == padded &&
        e->upload.offset >= required_offset && e->upload.offset % align == 0) {
        g_saved += padded;
        if (trimmed) g_trim.reused++;
        return e->upload;
    }
    Upload u;
    if (persistent && g_upload_kind != kUploadOther && cache_upload(p, size, padded, align, u)) {  // nvn_buffer_cache.cpp
        g_copies[p] = {size, padded, u, true};
        f = {p, g_generation, {size, padded, u, true}};
        return u;
    }
    u = upload_alloc(padded, align);
    const bool prefix = u.offset < required_offset;
    if (prefix) {
        // The small allocation cannot be bound at offset - required_offset. Reserve a prefix before copying;
        // cache the corrected subrange below so later draws do not repeat this fallback. The caller bounds
        // required_offset + padded by the validated vertex stream range (at most 64 MiB).
        u = upload_alloc(required_offset + padded, align);
        u.offset += required_offset, u.ptr += required_offset;
        g_trim.fallbacks++;
        g_trim.prefix_requested += required_offset + padded;
        g_trim.discarded_probes += padded;
    }
    const uint64_t copy_start = prefix ? plat::monotonic_ns() : 0;
    std::memcpy(u.ptr, p, size);
    if (padded > size) std::memset(u.ptr + size, 0, padded - size);
    if (trimmed) g_trim.copied += size;
    if (prefix) {
        g_trim.fallback_copied += size;
        g_trim.fallback_copy_ns += plat::monotonic_ns() - copy_start;
    }
    if (upload_stats_on()) count_copy(p, size);
    g_copies[p] = {size, padded, u};
    f = {p, g_generation, {size, padded, u}};
    g_copied += padded;
    return u;
}

Upload dedup_upload(const uint8_t* p, uint64_t size, uint64_t padded, uint64_t align, bool persistent) {
    return dedup_upload_impl(p, size, padded, align, persistent, 0, false);
}

Upload dedup_vertex_range(const uint8_t* base, uint64_t from, uint64_t end) {
    // draw_inputs validated 0 <= from < end <= stream size and aligned from to 256 bytes. Keep the cached Upload
    // anchored at the copied bytes; only the returned binding is rebased to preserve the draw's vertex indices.
    const uint64_t size = end - from, padded = (size + 15) & ~15ull;
    Upload u = dedup_upload_impl(base + from, size, padded, 16, false, from, true);
    u.offset -= from, u.ptr -= from;
    return u;
}

void dedup_reset() { g_copies.clear(), g_generation++; }

void dedup_invalidate(const uint8_t* p, uint64_t size) {
    // Entries starting before p may still reach into it: look back over the few that can.
    auto it = g_copies.lower_bound(p + size);
    while (it != g_copies.begin()) {
        --it;
        if (it->first + it->second.size <= p) {
            if (p - it->first > (64ll << 20)) break;  // nothing larger than 64 MB is copied
            continue;
        }
        if (Front& f = front_of(it->first); f.p == it->first) f.generation = 0;
        it = g_copies.erase(it);
    }
}

// c[0], the NVN driver's constants, as far as shaders read them (docs/nvn/TRANSLATOR.md): buffer descriptors
// {u64 GPU address; u32 size} of what is bound, which compute shaders search to find the buffer an address falls in
// (they wrote garbage with a zero table), and the maximum point size.
std::array<uint8_t, 0x1000> driver_constants(ShaderStage stage, int st) {
    std::array<uint8_t, 0x1000> c0{};
    auto put = [&](uint32_t at, const Range& r) {
        if (at + 12 > c0.size()) return;
        std::memcpy(c0.data() + at, &r.address, 8);
        uint32_t size = uint32_t(std::min<uint64_t>(r.size, 0xFFFFFFFFu));
        std::memcpy(c0.data() + at + 8, &size, 4);
    };
    if (stage == ShaderStage::Compute) {
        for (int n = 0; n < 16; n++) put(0x210 + 0x10 * n, g_state.uniforms[st][n]);
        for (int n = 0; n < 16; n++) put(0x310 + 0x10 * n, g_state.storage[st][n]);
    } else {
        int hw = stage == ShaderStage::Fragment ? 4 : 0;  // Maxwell stage numbers: vertex 0, fragment 4
        for (int n = 0; n < 16; n++) put(0x110 + 0x100 * hw + 0x10 * n, g_state.storage[st][n]);
        float max_point = 64.0f;
        std::memcpy(c0.data() + 0x610, &max_point, 4);
    }
    return c0;
}

void dedup_log() {
    if (g_copied + g_saved)
        log("nvn: uploads copied %.1f MB, reused %.1f MB", double(g_copied) / 1e6, double(g_saved) / 1e6);
    g_copied = g_saved = 0;
    if (g_trim.calls)
        log("nvn: trimmed vertices: %llu calls, %llu reused, %.2f MB copied; %llu prefix fallbacks "
            "(%.2f MB copied, %.2f MB prefix space requested, %.2f MB discarded probes, %.2f ms copying)",
            (unsigned long long)g_trim.calls, (unsigned long long)g_trim.reused, double(g_trim.copied) / 1e6,
            (unsigned long long)g_trim.fallbacks, double(g_trim.fallback_copied) / 1e6,
            double(g_trim.prefix_requested) / 1e6, double(g_trim.discarded_probes) / 1e6,
            double(g_trim.fallback_copy_ns) / 1e6);
    g_trim = {};
    static const char* names[kUploadKinds] = {"other", "vertex", "index", "uniform/storage"};
    for (int k = 0; k < kUploadKinds; k++) {
        KindStats& s = g_kind[k];
        if (s.copies)
            log("nvn: uploads of %s: %llu copies, %.1f MB, %.0f%% the same as their last copy", names[k],
                (unsigned long long)s.copies, double(s.bytes) / 1e6, 100.0 * double(s.same) / double(s.bytes));
        s = {};
    }
    if (!g_vertex_by_addr.empty()) {
        std::vector<std::pair<const uint8_t*, VertexSource>> top(g_vertex_by_addr.begin(), g_vertex_by_addr.end());
        std::sort(top.begin(), top.end(), [](const auto& x, const auto& y) { return x.second.bytes > y.second.bytes; });
        for (size_t k = 0; k < top.size() && k < 8; k++)
            log("nvn: vertex source #%zu at %llx: %.1f MB in %llu copies (last %llu bytes)", k,
                (unsigned long long)uintptr_t(top[k].first), double(top[k].second.bytes) / 1e6,
                (unsigned long long)top[k].second.copies, (unsigned long long)top[k].second.size);
        log("nvn: vertex sources: %zu addresses", top.size());
        g_vertex_by_addr.clear();
    }
}

}  // namespace nx::nvn::replay
