# Texture reuse and PanVK transition recovery

## Observed problems

A newly created tiled CPU texture can reuse storage still associated with a cached GPU image. Previously only pitch-linear textures were marked dirty when attaching to a cached image. Reused Chinese font pages therefore sampled the previous atlas with the new glyph coordinates. The cache now refreshes non-rendered CPU texture contents, while preserving GPU-rendered aliases, texel-written images, and the initial clear of tiled COMPRESSIBLE targets.

The packaged-texture-layout getter also requires an output argument. Passing only the builder left the second argument pointing at unrelated state. The corrected call preserves the existing tiling heuristic.

On Mali-G925 with PanVK faux123 v1.1.9 (Mesa 26.3 development), the first prologue transition drained large queues of texture writes. One capture contained 203,130 cube writes and two 21,805-write array queues. The arrays alone represented 974 MiB of payload. Replaying every superseded write caused excessive driver work and exhausted the upload budget. A tester confirmed that a build containing these fixes passes the transition and retains correct text rendering. Testing used the Asian 1.0.2 game release; the runtime fixes contain no game-build addresses or assets.

## Transfer changes

PanVK is identified by VK_DRIVER_ID_MESA_PANVK. Its queued-write changes are limited to the observed native-format textures: a 16x16 RGBA16F cube array with 384 face layers and five mips, and 512x512 native RGBA8/RGBA16F arrays with 16 layers and one effective mip.

View-relative layers are resolved before queueing. Within one drained batch, an earlier write is removed only when a later write covers its exact destination. Surviving partial overlaps keep chronological order and receive transfer-write dependencies. Full distinct cube faces are packed into contiguous-layer copy regions; holes remain untouched. The existing upload allocator retains data until its fence completes.

PanVK upload allocation is checked and its Android ring defaults to at least 384 MiB, with bounded spill allocations. Exhaustion stops before overwriting data still referenced by recorded commands. Allocation failures clean up created objects. Completed duplicate retirement references are released one at a time so the last reference can destroy its image, while live references keep ownership.

## Host checks

From the repository root, with Python 3 and a C++17 compiler:

```sh
python3 tests/test_nvn_shared_texture_refresh.py
python3 tests/test_nvn_panvk_texel_transfer.py
c++ -std=c++17 -Wall -Wextra -Werror -I runtime/src/nvn tests/nvn_upload_lifetime.cpp -o /tmp/nvn-upload-lifetime
/tmp/nvn-upload-lifetime
```

The Python fixtures compile the actual production functions. Their expected image contents come from an independent chronological CPU reference. Coverage includes cache reuse, preserved clears, view layers, partial overlaps, sparse faces, strided and multilayer data, invalid ranges, consecutive batches, and ordinary-driver behavior. A 76,800-write cube fixture becomes one command with five regions. Each 21,805-write array fixture retains 256 final regions with identical texture bytes. These are synthetic correctness checks, not device FPS benchmarks.

The five modified native translation units also compile for Android ARM64. Wider device and game-version coverage remains useful.
