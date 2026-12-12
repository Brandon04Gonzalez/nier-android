# CPU index bounds for vertex trimming

The vertex upload path scans an indexed draw to determine the minimum and maximum
vertex fetched. This happens before uploads and can repeat even when an existing
index upload is reused. The Android NDK r30 release object before this change uses
a scalar loop for each index width; upload deduplication does not deduplicate this
CPU scan. This identifies removable CPU work, not a measured frame-time bottleneck.

## Change

`nvn_index_bounds.h` reduces 16 bytes at a time using unsigned ARM64 NEON min/max
operations: 16 byte indices, eight 16-bit indices, or four 32-bit indices. It reads
only complete vectors in the supplied range, then handles the remaining indices
with scalar loads. Scalar loads use `memcpy` so unaligned guest addresses have
defined C++ behavior. Non-AArch64 builds use the portable scalar implementation;
the new NEON path is not enabled solely by the MSVC `_M_ARM64` macro.

The calculation preserves the existing trim semantics:

- The maximum representable index value is ignored as a restart sentinel for each
  width, as it was before this change. This does not change restart-enable policy.
- Empty, unavailable and all-restart inputs do not yield a range.
- Index reductions are unsigned, including values above `INT32_MAX`. The signed
  base vertex is applied after widening to 64 bits; a negative resulting minimum
  rejects the range without changing the output arguments.
- A draw recomputes its bounds from the same guest source as before. No result is
  cached between draws, and upload ordering, write-back handling and GPU ownership
  are unchanged.

A cheap precondition skips the bounds calculation if no used stream can enter the
existing trimming path. It checks only the used-stream mask, stream declaration,
nonzero bound address and bound size greater than 4096 bytes. The existing 64 MiB
cap cannot alter that threshold. It does not inspect or exclude GPU-written ranges.
The full existing trim validity and ownership checks still run afterward.

## Validation

The standalone test compares the production implementation with the former scalar
algorithm across 55,785 synthetic cases. It covers all three widths, every byte
alignment, every length from zero through 145, larger boundaries through 65,537
indices, random values, restart-only/mixed inputs, extrema, signed base vertices,
and invalid output preservation. Guard pages check reads at both ends of a range.
The stream gate is checked at 4096/4097 bytes and with unused, absent and null
streams. No game assets are needed.

```sh
c++ -std=c++20 -O2 tests/nvn_index_bounds_test.cpp -o /tmp/index-bounds-test
/tmp/index-bounds-test
python3 tests/test_nvn_trim_reuse.py
```

The test is also registered as `index_bounds` in the existing `NX_TESTS` CMake
configuration. The test uses explicit checks, so `NDEBUG` does not disable it.

Validated with GCC 11 on x86-64, AddressSanitizer and UndefinedBehaviorSanitizer,
and an NDK r30 static Android ARM64 executable under `qemu-aarch64-static`. The
actual ARM64 production translation unit compiles with the release build flags;
its disassembly has `umin`/`umax` and `uminv`/`umaxv` for all three index widths.
The existing 14 trimmed-upload/reuse tests also pass with the new header included.

QEMU verifies ARM64 execution and memory bounds; it is not a device benchmark.
No device FPS gain or end-to-end frame-time improvement is claimed by these tests.
