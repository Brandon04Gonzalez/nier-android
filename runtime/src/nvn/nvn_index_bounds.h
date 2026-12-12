#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <iterator>

#if defined(__aarch64__)
#include <arm_neon.h>
#endif

namespace nx::nvn::replay {

struct IndexBounds {
    uint32_t min = UINT32_MAX;
    uint32_t max = 0;
};

// Read exactly count indices. memcpy keeps the scalar path valid for unaligned guest addresses.
// The maximum value of each index type is the restart sentinel, as in the existing trim calculation.
template <typename T>
inline IndexBounds index_bounds_tail(const uint8_t* p, uint32_t count, IndexBounds out = {}) {
    constexpr uint32_t restart = T(~uint32_t(0));
    for (uint32_t k = 0; k < count; ++k, p += sizeof(T)) {
        T raw;
        std::memcpy(&raw, p, sizeof(raw));
        const uint32_t v = raw;
        if (v == restart) continue;
        out.min = out.min < v ? out.min : v;
        out.max = out.max > v ? out.max : v;
    }
    return out;
}

inline IndexBounds index_bounds_scalar(const uint8_t* p, uint32_t count, uint32_t index_bytes) {
    if (!p || !count) return {};
    if (index_bytes == 1) return index_bounds_tail<uint8_t>(p, count);
    if (index_bytes == 2) return index_bounds_tail<uint16_t>(p, count);
    return index_bounds_tail<uint32_t>(p, count);
}

inline IndexBounds index_bounds(const uint8_t* p, uint32_t count, uint32_t index_bytes) {
    if (!p || !count) return {};
#if defined(__aarch64__)
    // The sentinel is the identity for min; mask it to zero for max. A full-width byte load is
    // valid at every alignment. Never read a vector unless all 16 bytes belong to this index range.
    if (index_bytes == 1 && count >= 16) {
        const uint8x16_t restart = vdupq_n_u8(UINT8_MAX);
        uint8x16_t mn = restart, mx = vdupq_n_u8(0);
        do {
            const uint8x16_t v = vld1q_u8(p);
            mn = vminq_u8(mn, v);
            mx = vmaxq_u8(mx, vbicq_u8(v, vceqq_u8(v, restart)));
            p += 16;
            count -= 16;
        } while (count >= 16);
        const uint32_t minimum = vminvq_u8(mn);
        return index_bounds_tail<uint8_t>(p, count, {minimum == UINT8_MAX ? UINT32_MAX : minimum, vmaxvq_u8(mx)});
    }
    if (index_bytes == 2 && count >= 8) {
        const uint16x8_t restart = vdupq_n_u16(UINT16_MAX);
        uint16x8_t mn = restart, mx = vdupq_n_u16(0);
        do {
            const uint16x8_t v = vreinterpretq_u16_u8(vld1q_u8(p));
            mn = vminq_u16(mn, v);
            mx = vmaxq_u16(mx, vbicq_u16(v, vceqq_u16(v, restart)));
            p += 16;
            count -= 8;
        } while (count >= 8);
        const uint32_t minimum = vminvq_u16(mn);
        return index_bounds_tail<uint16_t>(p, count, {minimum == UINT16_MAX ? UINT32_MAX : minimum, vmaxvq_u16(mx)});
    }
    if (index_bytes != 1 && index_bytes != 2 && count >= 4) {
        const uint32x4_t restart = vdupq_n_u32(UINT32_MAX);
        uint32x4_t mn = restart, mx = vdupq_n_u32(0);
        do {
            const uint32x4_t v = vreinterpretq_u32_u8(vld1q_u8(p));
            mn = vminq_u32(mn, v);
            mx = vmaxq_u32(mx, vbicq_u32(v, vceqq_u32(v, restart)));
            p += 16;
            count -= 4;
        } while (count >= 4);
        return index_bounds_tail<uint32_t>(p, count, {vminvq_u32(mn), vmaxvq_u32(mx)});
    }
#endif
    return index_bounds_scalar(p, count, index_bytes);
}

inline bool fetched_index_range(const uint8_t* p, uint32_t count, uint32_t index_bytes, int32_t base_vertex,
                                uint64_t& lo, uint64_t& hi) {
    const IndexBounds bounds = index_bounds(p, count, index_bytes);
    if (bounds.min == UINT32_MAX || int64_t(bounds.min) + base_vertex < 0) return false;
    lo = uint64_t(int64_t(bounds.min) + base_vertex);
    hi = uint64_t(int64_t(bounds.max) + base_vertex);
    return true;
}

// A necessary (not sufficient) condition for entering the existing >4096-byte trim path.
// Do not inspect guest bytes, pending writes, or GPU-written state here: this is only a cheap gate.
// The existing 64 MiB size cap does not change which nonzero ranges exceed 4096 bytes.
template <typename Ranges>
inline bool vertex_trim_needs_range(uint32_t used, const Ranges& ranges, std::size_t stream_count) {
    for (uint32_t s = 0; s < 15 && s < std::size(ranges) && s < stream_count; ++s) {
        if ((used >> s & 1) && ranges[s].address && ranges[s].size > 4096) return true;
    }
    return false;
}

}  // namespace nx::nvn::replay
