// Standalone: c++ -std=c++20 -O2 tests/nvn_index_bounds_test.cpp -o /tmp/index-bounds-test
#include "../runtime/src/nvn/nvn_index_bounds.h"

#include <array>
#include <cstdio>
#include <cstdlib>
#include <limits>
#include <vector>
#if defined(__unix__) || defined(__APPLE__)
#include <sys/mman.h>
#include <unistd.h>
#endif

using namespace nx::nvn::replay;

static uint64_t cases = 0;
static void require(bool ok, const char* message) {
    if (!ok) {
        std::fprintf(stderr, "FAIL: %s (case %llu)\n", message, (unsigned long long)cases);
        std::abort();
    }
}

// Independent reference: the original scalar algorithm, with memcpy for defined unaligned reads.
static IndexBounds reference(const uint8_t* p, uint32_t count, uint32_t width) {
    IndexBounds out;
    if (!p) return out;
    const uint32_t restart = width == 1 ? 0xff : width == 2 ? 0xffff : UINT32_MAX;
    for (uint32_t i = 0; i < count; ++i) {
        uint32_t value;
        if (width == 1) value = p[i];
        else if (width == 2) { uint16_t v; std::memcpy(&v, p + i * 2, 2); value = v; }
        else std::memcpy(&value, p + i * 4, 4);
        if (value == restart) continue;
        if (value < out.min) out.min = value;
        if (value > out.max) out.max = value;
    }
    return out;
}

static uint32_t rng_state = 0x91e10da5;
static uint32_t random_value() {
    rng_state ^= rng_state << 13;
    rng_state ^= rng_state >> 17;
    rng_state ^= rng_state << 5;
    return rng_state;
}

static void put(uint8_t* p, uint32_t width, uint32_t value) {
    if (width == 1) { const uint8_t v = uint8_t(value); std::memcpy(p, &v, 1); }
    else if (width == 2) { const uint16_t v = uint16_t(value); std::memcpy(p, &v, 2); }
    else std::memcpy(p, &value, 4);
}

static void check(const uint8_t* p, uint32_t count, uint32_t width) {
    ++cases;
    const IndexBounds expected = reference(p, count, width);
    const IndexBounds got = index_bounds(p, count, width);
    const IndexBounds scalar = index_bounds_scalar(p, count, width);
    require(got.min == expected.min && got.max == expected.max, "vector/scalar bounds differ from original");
    require(scalar.min == expected.min && scalar.max == expected.max, "portable bounds differ from original");
    const int32_t bases[] = {0, 1, -1, -255, -65535, INT32_MIN, INT32_MAX};
    for (const int32_t base : bases) {
        const bool valid = expected.min != UINT32_MAX && int64_t(expected.min) + base >= 0;
        uint64_t lo = 0x123456789abcdef0, hi = 0xfedcba9876543210;
        require(fetched_index_range(p, count, width, base, lo, hi) == valid, "base vertex validity differs");
        if (valid) {
            require(lo == uint64_t(int64_t(expected.min) + base) &&
                    hi == uint64_t(int64_t(expected.max) + base), "base vertex range differs");
        } else {
            require(lo == 0x123456789abcdef0 && hi == 0xfedcba9876543210, "invalid range changed outputs");
        }
    }
}

static void patterns(uint8_t* p, uint32_t count, uint32_t width) {
    const uint32_t restart = width == 1 ? UINT8_MAX : width == 2 ? UINT16_MAX : UINT32_MAX;
    for (uint32_t pattern = 0; pattern < 7; ++pattern) {
        for (uint32_t i = 0; i < count; ++i) {
            uint32_t value = pattern == 0 ? restart : pattern == 1 ? 0 : pattern == 2 ? restart - 1 :
                pattern == 3 ? (i & 1 ? restart : i) : pattern == 4 ? random_value() :
                pattern == 5 ? (i == count - 1 ? 1 : restart) : (i == 0 ? restart - 1 : restart);
            put(p + size_t(i) * width, width, value);
        }
        check(p, count, width);
    }
}

static void stream_gate() {
    struct Range { uint64_t address = 0, size = 0; };
    std::array<Range, 16> ranges{};
    require(!vertex_trim_needs_range(0xffff, ranges, 16), "empty stream requires bounds");
    ranges[0] = {1, 4096};
    require(!vertex_trim_needs_range(1, ranges, 16), "4096-byte stream requires bounds");
    ranges[0].size = 4097;
    require(vertex_trim_needs_range(1, ranges, 16), "4097-byte used stream skipped");
    require(!vertex_trim_needs_range(2, ranges, 16), "unused stream requires bounds");
    require(!vertex_trim_needs_range(1, ranges, 0), "undeclared stream requires bounds");
    ranges[0].address = 0;
    require(!vertex_trim_needs_range(1, ranges, 16), "null-address stream requires bounds");
    ranges[14] = {1, UINT64_MAX};
    require(vertex_trim_needs_range(1u << 14, ranges, 15), "large capped stream skipped");
    require(!vertex_trim_needs_range(1u << 14, ranges, 14), "missing stream declaration requires bounds");
    ranges[14] = {};
    ranges[15] = {1, 8192};
    require(!vertex_trim_needs_range(1u << 15, ranges, 16), "unused stream slot 15 requires bounds");
    Range bound_ranges[16]{};
    bound_ranges[3] = {1, 8192};
    require(vertex_trim_needs_range(1u << 3, bound_ranges, 16), "built-in range array skipped");
    std::array<Range, 0> empty{};
    require(!vertex_trim_needs_range(UINT32_MAX, empty, 16), "empty range array requires bounds");
}

int main() {
    for (uint32_t width : {1u, 2u, 4u}) {
        check(nullptr, 0, width);
        check(nullptr, 7, width);
        // All vector boundaries, every byte alignment, sentinel-only/mixed tails, and random data.
        for (uint32_t count = 0; count <= 145; ++count) {
            std::vector<uint8_t> bytes(size_t(count) * width + 32);
            for (uint32_t offset = 0; offset < 16; ++offset) patterns(bytes.data() + offset, count, width);
        }
        for (uint32_t count : {255u, 256u, 257u, 4095u, 4096u, 4097u, 65537u}) {
            std::vector<uint8_t> bytes(size_t(count) * width + 16);
            for (uint32_t offset : {0u, 1u, 7u, 15u}) patterns(bytes.data() + offset, count, width);
        }
        // Known unsigned extrema on both sides of INT32_MAX, then an all-sentinel vector plus a tail.
        std::vector<uint8_t> extremes(17 * width);
        for (uint32_t i = 0; i < 17; ++i) put(extremes.data() + i * width, width,
            i % 4 == 0 ? 0x80000000u : i % 4 == 1 ? 0x7fffffffu : i % 4 == 2 ? 0xfffffffeu : UINT32_MAX);
        check(extremes.data(), 17, width);
    }
#if defined(__unix__) || defined(__APPLE__)
    // Guard pages verify that the production vector loop and scalar tails never read outside the slice.
    const size_t page = size_t(sysconf(_SC_PAGESIZE));
    auto* mapping = static_cast<uint8_t*>(mmap(nullptr, page * 3, PROT_NONE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0));
    require(mapping != MAP_FAILED, "mmap guard pages");
    require(mprotect(mapping + page, page, PROT_READ | PROT_WRITE) == 0, "mprotect test page");
    for (uint32_t width : {1u, 2u, 4u}) {
        for (uint32_t count = 0; count <= 145; ++count) {
            patterns(mapping + 2 * page - size_t(count) * width, count, width);
            patterns(mapping + page, count, width);
        }
    }
    require(munmap(mapping, page * 3) == 0, "munmap guard pages");
#endif
    stream_gate();
#if defined(__aarch64__)
    std::printf("PASS: %llu index-bound cases, ARM64 NEON, base vertices, stream gate and guard pages\n", (unsigned long long)cases);
#else
    std::printf("PASS: %llu index-bound cases, portable scalar, base vertices, stream gate and guard pages\n", (unsigned long long)cases);
#endif
}
