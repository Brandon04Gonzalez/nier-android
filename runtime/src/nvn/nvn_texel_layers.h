#pragma once
#include <cstdint>
#include <limits>

namespace nx::nvn {
// NVN copy-region z is view-relative for array and cube textures.
constexpr bool texel_layered_target(uint32_t target) {
    return target == 3 || target == 4 || target == 6 || target == 8 || target == 9;
}
inline bool resolve_texel_z(uint32_t target, uint32_t base, uint32_t count,
                           uint32_t z, uint32_t depth, uint32_t& absolute) {
    absolute = z;
    if (!texel_layered_target(target)) return true;
    if (!depth || (count && (z >= count || depth > count - z))) return false;
    if (uint64_t(base) + z + depth - 1 > std::numeric_limits<uint32_t>::max()) return false;
    absolute = base + z;
    return true;
}
constexpr bool texel_layers_fit(uint32_t layers, uint32_t first, uint32_t count) {
    return count && first < layers && count <= layers - first;
}
} // namespace nx::nvn
