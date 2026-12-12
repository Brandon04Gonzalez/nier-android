#pragma once
#include <cstdint>
namespace nx::nvn {
constexpr uint64_t kPanvkSpillBudget = 256ull << 20;
constexpr bool panvk_spill_fits(uint64_t used, uint64_t request) {
    return used <= kPanvkSpillBudget && request <= kPanvkSpillBudget - used;
}
constexpr bool upload_ring_fits(uint64_t capacity, uint64_t tail, uint64_t at, uint64_t size) {
    return capacity && at >= tail && at-tail <= capacity && size <= capacity-(at-tail);
}
// Padding at the beginning of an empty submit can be skipped after all earlier
// submits have retired. Never reclaim any bytes referenced in this submit.
constexpr bool empty_submit_can_skip_padding(uint64_t head, uint64_t begin, uint64_t at,
                                            uint64_t size, uint64_t capacity) {
    return head == begin && at >= head && size <= capacity;
}
}
