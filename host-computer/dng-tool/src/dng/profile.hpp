#pragma once
#include <algorithm>
#include <array>
#include <cstdint>
#include <stdexcept>
#include <string>
#include <vector>

namespace dng {
using Bytes = std::vector<uint8_t>;
using Digest = std::array<uint8_t, 32>;
struct Damaged : std::runtime_error {
    using runtime_error::runtime_error;
};
inline void require(bool test, const std::string &reason) {
    if (!test)
        throw std::runtime_error(reason);
}

struct Profile {
    uint32_t width = 0, strip = 0;
    std::array<uint32_t, 3> pos{};
    bool ready = false;
};
Profile inspect(const Bytes &header, uint64_t size);
const std::array<Bytes, 3> &technical();

struct Frame {
    std::string name, identity, revision;
    uint64_t size = 0;
    Profile profile;
    std::array<Bytes, 3> saved;
    Digest header{}, original{}, output{}, raw{};
    // Always reconstruct and validate the legacy header before trusting journal offsets.
    Bytes legacyHeader(const Bytes &data, bool interrupted) const;
    void patch(Bytes &data, bool restore) const;
};
struct Roll {
    std::string source, volume, destination;
    std::vector<Frame> frames;
    Bytes encode() const;
    static Roll decode(const Bytes &bytes);
};
} // namespace dng
