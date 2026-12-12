#pragma once
#include <array>
#include <cstddef>
#include <cstdint>
#include <vector>

namespace nx::nvn {
// Scoped to NieR's observed RGBA16F lighting cube array: 16x16,
// 384 face-layers, five mip levels. Every accepted write covers
// exactly one whole subresource. Reordering disjoint destinations
// within the drained batch cannot alter its final contents.
struct CubeCopyRun {
    uint32_t level, first_layer, layers, extent;
    std::size_t first_write;
    uint64_t offset;
};
struct CubeCopyPlan {
    std::vector<std::size_t> order;
    std::vector<CubeCopyRun> runs;
    uint64_t bytes = 0;
};
template<class Write>
bool plan_cube_copies(const std::vector<Write>& writes, const std::vector<uint8_t>& keep,
                      CubeCopyPlan& out) {
    constexpr uint32_t layers = 384, levels = 5, side = 16, bpp = 8;
    out = {};
    if (writes.size() != keep.size()) return false;
    std::array<std::size_t, layers * levels> slots;
    slots.fill(SIZE_MAX);
    for (std::size_t i = 0; i < writes.size(); ++i) {
        if (keep[i] == 2) continue; // already proven overwritten by a later exact region
        if (keep[i] != 1) return false;
        const auto& w = writes[i];
        if (w.level >= levels || w.z >= layers || w.x || w.y || w.d != 1)
            return false;
        const uint32_t n = side >> w.level;
        if (w.w != n || w.h != n || w.data.size() != uint64_t(n)*n*bpp)
            return false;
        auto& slot = slots[w.level * layers + w.z];
        if (slot != SIZE_MAX) return false; // no overlapping regions, even if identical
        slot = i;
    }
    for (uint32_t level = 0; level < levels; ++level) {
        const uint32_t n = side >> level;
        for (uint32_t layer = 0; layer < layers;) {
            if (slots[level * layers + layer] == SIZE_MAX) { ++layer; continue; }
            const uint32_t first = layer;
            const std::size_t index = out.order.size();
            do {
                out.order.push_back(slots[level * layers + layer]);
                ++layer;
            } while (layer < layers && slots[level * layers + layer] != SIZE_MAX);
            // Offset of each Vulkan region is a multiple of 16. All layers
            // within a region are tightly packed, including 8-byte 1x1 faces.
            out.bytes = (out.bytes + 15) & ~15ull;
            out.runs.push_back({level,first,layer-first,n,index,out.bytes});
            out.bytes += uint64_t(layer-first)*n*n*bpp;
        }
    }
    return !out.order.empty();
}
}
