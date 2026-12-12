#!/usr/bin/env python3
"""Regression for cached NVN images after CPU storage is reused.

The harness compiles the production StorageKey, image_of cache-hit path,
Texture::mark_dirty, and ensure_contents. Only object lookup, Vulkan image
creation, and the GPU upload backend are replaced by fixtures. The upload
fixture copies the current backing bytes so the test checks the rendered
content decision, not just whether a dirty flag was assigned.

Run from the repository: python3 tests/test_nvn_shared_texture_refresh.py
"""
from pathlib import Path
import os
import shutil
import subprocess
import tempfile
import unittest


def function(source, signature):
    start = source.index(signature)
    opening = source.index("{", start)
    depth = 0
    for pos in range(opening, len(source)):
        if source[pos] == "{":
            depth += 1
        elif source[pos] == "}":
            depth -= 1
            if depth == 0:
                return source[start:pos + 1]
    raise AssertionError("Unclosed production function: " + signature)


PREFIX = r'''
#include <algorithm>
#include <atomic>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <map>
#include <memory>
#include <stdexcept>
#include <tuple>
#include <vector>

using VkCommandBuffer = int;
constexpr int VK_IMAGE_LAYOUT_UNDEFINED = 0;
constexpr int VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL = 1;
constexpr int VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL = 2;
constexpr unsigned VK_IMAGE_ASPECT_COLOR_BIT = 1;
struct VkImageSubresourceRange { unsigned aspect, level, levels, layer, layers; };
struct VkClearColorValue { float value[4]{}; };
struct GpuImage {
    uintptr_t image = 1;
    bool alpha_from_r = false, rendered = false, uploaded = true, texels = false, hud = false;
    int layout = VK_IMAGE_LAYOUT_SHADER_READ_ONLY_OPTIMAL;
    unsigned aspect = VK_IMAGE_ASPECT_COLOR_BIT, levels = 1, layers = 1;
    std::vector<uint8_t> data;
};
struct Texture {
    uint64_t memory = 0;
    uint32_t format = 0x7d, width = 2048, height = 2048, depth = 1, levels = 1;
    uint32_t target = 1, samples = 1, stride = 0, flags = 0;
    uint8_t swizzle[4]{2, 3, 4, 5};
    std::atomic<uint32_t> pool_swizzle{0};
    std::atomic<bool> dirty{false}, has_writes{false};
    std::atomic<uint64_t> dirty_lo{UINT64_MAX}, dirty_hi{0};
    std::shared_ptr<GpuImage> image;
    // Production mark_dirty is inserted here.
__MARK_DIRTY__
};
static std::map<uint64_t, Texture*> objects;
template <typename T> T* get(uint64_t guest) {
    auto it = objects.find(guest);
    return it == objects.end() ? nullptr : it->second;
}
template <typename... A> void log(const char*, A...) {}
static size_t upload_calls = 0, apply_calls = 0;
static uint64_t last_lo = 0, last_hi = 0;
static void upload_texture(VkCommandBuffer, const Texture& texture, GpuImage& image,
                           uint64_t lo, uint64_t hi) {
    ++upload_calls;
    last_lo = lo;
    last_hi = hi;
    const auto* bytes = reinterpret_cast<const uint8_t*>(texture.memory);
    image.data.assign(bytes, bytes + 64);
    image.uploaded = true;
}
static void apply_texel_writes(VkCommandBuffer, Texture&, GpuImage&) { ++apply_calls; }
static bool tex_audit(const Texture&, GpuImage&, bool) { return false; }
template <typename... A> void film_trace(const A&...) {}
static void transition(VkCommandBuffer, GpuImage& image, int layout) { image.layout = layout; }
static void clear_image(VkCommandBuffer, GpuImage& image, bool = false) { image.data.assign(64, 0); }
static void p_vkCmdClearColorImage(VkCommandBuffer, uintptr_t, int, const VkClearColorValue*,
                                  int, const VkImageSubresourceRange*) {}
'''


SUFFIX = r'''
static void require(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}
struct Scenario {
    std::vector<uint8_t> backing = std::vector<uint8_t>(64, 35);
    Texture previous, current;
    std::shared_ptr<GpuImage> image = std::make_shared<GpuImage>();
    Scenario(uint32_t stride = 0, uint32_t flags = 0, bool rendered = false, bool texels = false) {
        objects.clear();
        g_live_images.clear();
        upload_calls = apply_calls = 0;
        previous.memory = current.memory = reinterpret_cast<uint64_t>(backing.data());
        previous.stride = current.stride = stride;
        previous.flags = current.flags = flags;
        image->data.assign(64, 36);  // The previous font sheet is still in the GPU image.
        image->rendered = rendered;
        image->texels = texels;
        previous.image = image;  // The old descriptor/snapshot keeps the cache entry alive.
        objects[1] = &previous;
        objects[2] = &current;
        g_live_images[StorageKey{current.memory, current.format, current.width, current.height,
                                 current.depth, current.levels, current.target, current.samples, 0}] = image;
    }
};

int main(int argc, char**) {
    try {
        if (argc > 1) {
            Scenario fixture;
            require(ensure_contents(0, 2) == fixture.image.get(), "bisect mode lost sharing");
            require(upload_calls == 0 && fixture.image->data.front() == 36,
                    "NX_SHARE_KEEP no longer preserves the old policy");
            std::puts("NX_SHARE_KEEP preserved");
            return 0;
        }
        {
            Scenario fixture;
            require(ensure_contents(0, 2) == fixture.image.get(), "font image was not shared");
            require(upload_calls == 1 && fixture.image->data == fixture.backing,
                    "new tiled font35 texture retained font36 GPU bytes");
            require(last_lo == 0 && last_hi == UINT64_MAX, "font atlas refresh was not complete");
            require(!fixture.current.dirty, "dirty range was not consumed by ensure_contents");
            for (int draw = 0; draw < 100; ++draw) {
                require(image_of(2) == fixture.image.get(), "stable object lost its image");
                ensure_contents(0, 2);
            }
            require(upload_calls == 1, "stable texture uploaded again on a later draw");
            require(ensure_contents(0, 1) == fixture.image.get() && upload_calls == 1,
                    "already-associated old alias caused an extra upload");
        }
        {
            Scenario fixture(8192);  // Existing pitch-linear video behavior remains intact.
            ensure_contents(0, 2);
            require(upload_calls == 1 && fixture.image->data == fixture.backing,
                    "pitch-linear replacement did not refresh");
        }
        {
            Scenario fixture(0, 8, true);
            auto before = fixture.image->data;
            ensure_contents(0, 2);
            require(upload_calls == 0 && fixture.image->data == before && !fixture.current.dirty,
                    "rendered alias overwrote GPU-owned data with CPU bytes");
        }
        {
            Scenario fixture(0, 0, false, true);
            auto before = fixture.image->data;
            ensure_contents(0, 2);
            require(upload_calls == 0 && fixture.image->data == before && apply_calls == 1,
                    "texel-write ownership was lost when associating a new alias");
        }
        {
            Scenario fixture(0, 8);  // A compressible target cleared before its first draw.
            fixture.image->data.assign(64, 0);
            ensure_contents(0, 2);
            require(upload_calls == 0 && fixture.image->data == std::vector<uint8_t>(64, 0),
                    "cleared compressible alias uploaded stale CPU backing");
        }
        {
            Scenario fixture(8192, 8);  // Pitch-linear CPU video may carry the compressible flag.
            ensure_contents(0, 2);
            require(upload_calls == 1 && fixture.image->data == fixture.backing,
                    "compressible pitch-linear CPU image stopped refreshing");
        }
        std::puts("shared-image regressions passed: tiled replacement, one-time upload, rendered/texel/cleared aliases, linear video");
        return 0;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "%s\n", error.what());
        return 1;
    }
}
'''


class SharedTextureRefresh(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(__file__).resolve().parents[1]
        cls.compiler = shutil.which("c++") or shutil.which("g++") or shutil.which("clang++")
        if not cls.compiler:
            raise unittest.SkipTest("A host C++17 compiler is required")
        image_source = (cls.root / "runtime/src/nvn/nvn_image.cpp").read_text()
        header_source = (cls.root / "runtime/src/nvn/nvn.h").read_text()
        pipeline_source = (cls.root / "runtime/src/nvn/nvn_pipeline.cpp").read_text()
        storage = image_source[image_source.index("struct StorageKey {"):image_source.index("// NX_HUD_1080=")]
        image_path = function(image_source, "GpuImage* image_of(uint64_t guest)")
        # Every scenario must hit an existing image; an allocation is a test failure.
        image_path = image_path[:image_path.index("    if ((t->image = reuse_image(*t)))")]
        image_path += '    throw std::runtime_error("unexpected cache miss");\n}\n'
        mark_dirty = function(header_source, "void mark_dirty(uint64_t lo, uint64_t hi)")
        ensure = function(pipeline_source, "GpuImage* ensure_contents(VkCommandBuffer cb, uint64_t texture)")
        cls.source = PREFIX.replace("__MARK_DIRTY__", mark_dirty) + storage + image_path + ensure + SUFFIX
        cls.environment = dict(os.environ)
        for name in ("NX_KEY_SWIZZLE", "NX_NO_IMAGE_SHARE", "NX_SHARE_NO_POOL_SWIZZLE", "NX_SHARE_KEEP",
                     "NX_TEXELS_REUPLOAD", "NX_RT_UPLOAD", "NX_ALIAS_MAGENTA"):
            cls.environment.pop(name, None)

    def run_variant(self, source, keep=False):
        with tempfile.TemporaryDirectory(prefix="nvn-shared-image-") as directory:
            directory = Path(directory)
            cpp = directory / "regression.cpp"
            executable = directory / "regression"
            cpp.write_text(source)
            result = subprocess.run([self.compiler, "-std=c++17", "-O1", str(cpp), "-o", str(executable)],
                                    capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            environment = dict(self.environment)
            args = [str(executable)]
            if keep:
                environment["NX_SHARE_KEEP"] = "1"
                args.append("keep")
            return subprocess.run(args, env=environment, capture_output=True, text=True)

    def test_production_replacement_and_aliases(self):
        result = self.run_variant(self.source)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_old_stride_guard_reproduces_font_failure(self):
        current = "if (!keep && !shared->rendered && (t->stride || !(t->flags & 0x8)))"
        self.assertEqual(self.source.count(current), 1, "Production refresh policy changed; update the mutation test")
        old = self.source.replace(current, "if (!keep && t->stride && !shared->rendered)")
        result = self.run_variant(old)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("new tiled font35 texture retained font36 GPU bytes", result.stderr)

    def test_unrestricted_refresh_would_break_cleared_targets(self):
        current = "if (!keep && !shared->rendered && (t->stride || !(t->flags & 0x8)))"
        self.assertEqual(self.source.count(current), 1)
        broad = self.source.replace(current, "if (!keep && !shared->rendered)")
        result = self.run_variant(broad)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("cleared compressible alias uploaded stale CPU backing", result.stderr)

    def test_existing_bisect_override(self):
        result = self.run_variant(self.source, keep=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
