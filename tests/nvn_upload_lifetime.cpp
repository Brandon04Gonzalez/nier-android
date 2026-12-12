#include "nvn_upload_budget.h"
#include "nvn_retire_refs.h"
#include <cassert>
using namespace nx::nvn;
struct Image { bool alive = true; };
int main() {
    constexpr uint64_t old_ring = 128ull << 20, ring = 384ull << 20;
    constexpr uint64_t observed = 134218848;
    static_assert(observed == old_ring + 1120);
    static_assert(!upload_ring_fits(old_ring, 0, 0, observed));
    static_assert(upload_ring_fits(ring, 0, 0, observed));
    static_assert(upload_ring_fits(ring, 0, 0, 312ull << 20));
    assert(upload_ring_fits(ring, 64, 64, ring));
    assert(!upload_ring_fits(ring, 64, 65, ring));
    assert(!upload_ring_fits(ring, 64, 63, 1));
    assert(!upload_ring_fits(ring, 0, 0, ring + 1));
    assert(!upload_ring_fits(0, 0, 0, 1));
    // Padding is reclaimable only when the current submit owns no bytes.
    assert(!empty_submit_can_skip_padding(old_ring, 0, ring, 1120, ring));
    assert(empty_submit_can_skip_padding(old_ring, old_ring, ring, 1120, ring));
    assert(!empty_submit_can_skip_padding(old_ring, old_ring, ring, ring + 1, ring));
    assert(panvk_spill_fits(0, kPanvkSpillBudget));
    assert(panvk_spill_fits(kPanvkSpillBudget - 16, 16));
    assert(!panvk_spill_fits(kPanvkSpillBudget - 16, 17));
    assert(!panvk_spill_fits(kPanvkSpillBudget, 1));
    assert(!panvk_spill_fits(UINT64_MAX, 1));
    unsigned frees = 0;
    auto destroy = [&](Image& image) { assert(image.alive); image.alive = false; ++frees; return true; };
    auto image = std::make_shared<Image>();
    std::weak_ptr<Image> weak = image;
    std::vector<std::shared_ptr<Image>> dead{image, image};
    image.reset();
    auto stats = release_retired_image_refs(dead, destroy);
    assert(stats.shared == 1 && stats.destroyed == 1 && frees == 1 && weak.expired());
    // A still-live texture or a later fence retains ownership.
    auto live = std::make_shared<Image>();
    dead = {live, live};
    stats = release_retired_image_refs(dead, destroy);
    assert(stats.shared == 2 && !stats.destroyed && live->alive && live.use_count() == 1);
    dead = {std::move(live)};
    stats = release_retired_image_refs(dead, destroy);
    assert(stats.destroyed == 1 && frees == 2);
    dead = {nullptr, std::make_shared<Image>(), std::make_shared<Image>()};
    stats = release_retired_image_refs(dead, destroy);
    assert(stats.destroyed == 2 && frees == 4);
}
