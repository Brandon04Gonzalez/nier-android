#pragma once
#include <cstdint>
#include <memory>
#include <vector>

namespace nx::nvn {
struct ImageRetirementStats { uint64_t shared = 0, destroyed = 0; };
// All entries are fence-retired. Drop a retired alias before checking the next
// alias, so the last one can destroy its Vulkan resources. A live texture or a
// not-yet-retired entry still owns a reference and prevents premature destruction.
template<class T, class Destroy>
ImageRetirementStats release_retired_image_refs(std::vector<std::shared_ptr<T>>& refs, Destroy destroy) {
    ImageRetirementStats stats;
    for (auto& ref : refs) {
        auto img = std::move(ref);
        if (!img) continue;
        if (img.use_count() > 1) { ++stats.shared; continue; }
        if (destroy(*img)) ++stats.destroyed;
    }
    return stats;
}
} // namespace nx::nvn
