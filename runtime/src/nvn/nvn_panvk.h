#pragma once

namespace nx::nvn {
// Positively identify Mesa PanVK; do not apply its workarounds to every Mali driver.
bool is_panvk();
}  // namespace nx::nvn
