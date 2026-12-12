#pragma once

namespace nx::nvn {
// Geometry observed in NieR's repeatedly updated lighting cube array.
// Driver gating is applied at the call sites.
template<class TextureLike>
constexpr bool nier_lighting_cube(const TextureLike& t) {
    return t.target == 9 && t.width == 16 && t.height == 16 &&
           t.depth == 384 && t.levels == 5 && t.format == 0x29 &&
           t.samples <= 1;
}
// The transition also drains two large native-format 2D-array queues.
// Match their observed geometry. image_of normalizes a zero level count
// to one; accept that same effective one-mip image here. Compressed font
// pages and other textures continue to use the existing path.
template<class TextureLike>
constexpr bool nier_texel_array(const TextureLike& t) {
    return t.target == 4 && t.width == 512 && t.height == 512 &&
           t.depth == 16 && t.levels <= 1 &&
           (t.format == 0x25 || t.format == 0x29) && t.samples <= 1;
}

template<class TextureLike>
constexpr bool nier_batched_texel_target(const TextureLike& t) {
    return nier_lighting_cube(t) || nier_texel_array(t);
}
}  // namespace nx::nvn
