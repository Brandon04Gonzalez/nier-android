#pragma once
#include <array>
#include <cstdint>
#include <cstddef>
#include <set>
#include <vector>

namespace nx::nvn {
// Plan the final writes of one drained batch, in original chronological order.
// A later exact destination overwrites the entire earlier one; partial overlaps
// and independent subresources must keep their relative order.
template<class Write, class Valid>
std::vector<uint8_t> plan_texel_batch(const std::vector<Write>& writes, Valid valid, bool dedup) {
    std::vector<uint8_t> keep(writes.size(), 0); // 0 invalid, 1 keep, 2 overwritten
    std::set<std::array<uint32_t,7>> seen;
    for (std::size_t i = writes.size(); i-- > 0;) {
        const auto& w = writes[i];
        if (!valid(w)) continue;
        if (!dedup || seen.insert({w.level,w.x,w.y,w.z,w.w,w.h,w.d}).second) keep[i] = 1;
        else keep[i] = 2;
    }
    return keep;
}
constexpr bool texel_range_fits(uint32_t limit,uint32_t start,uint32_t count) {
    return count && start < limit && count <= limit - start;
}
constexpr bool texel_bytes_fit(uint64_t size,uint32_t w,uint32_t h,uint32_t d,uint32_t b) {
    // Division before multiplication: no overflow even for corrupt dimensions.
    if (!w || !h || !d || !b) return false;
    if (size % b) return false;
    size /= b;
    if (size % d) return false;
    size /= d;
    if (size % h) return false;
    return size / h == w;
}
}
