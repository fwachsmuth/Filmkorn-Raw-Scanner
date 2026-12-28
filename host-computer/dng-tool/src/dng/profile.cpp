#include "profile.hpp"
#include <map>
#include <utility>

namespace dng {
namespace {
uint32_t get(const Bytes &b, size_t i, int n = 4) {
    if (i > b.size() || size_t(n) > b.size() - i)
        throw Damaged("Truncated header");
    uint32_t v = 0;
    for (int j = n - 1; j >= 0; --j)
        v = (v << 8) | b[i + j];
    return v;
}
void put(Bytes &b, uint64_t x, int n = 4) {
    for (int i = 0; i < n; ++i) {
        b.push_back(uint8_t(x));
        x >>= 8;
    }
}
Bytes ascii(std::string s) {
    Bytes b(s.begin(), s.end());
    b.push_back(0);
    return b;
}
const auto cameraModel = ascii("RaspberryPi imx477");
const std::map<unsigned, std::pair<unsigned, unsigned>> layout{
    {254, {4, 1}},    {256, {4, 1}},    {257, {4, 1}},   {258, {3, 1}},    {259, {3, 1}},   {262, {3, 1}},
    {271, {2, 12}},   {272, {2, 7}},    {273, {4, 1}},   {274, {3, 1}},    {277, {3, 1}},   {279, {4, 1}},
    {305, {2, 6}},    {339, {3, 1}},    {33421, {3, 2}}, {33422, {1, 4}},  {33434, {5, 1}}, {34855, {3, 1}},
    {50706, {1, 4}},  {50707, {1, 4}},  {50713, {3, 2}}, {50714, {3, 4}},  {50717, {3, 1}}, {50721, {10, 9}},
    {50723, {10, 9}}, {50724, {10, 9}}, {50728, {5, 3}}, {50730, {10, 1}}, {50778, {3, 1}}, {50781, {1, 0}},
    {50936, {2, 26}}, {50941, {4, 1}}, {50708, {2, unsigned(cameraModel.size())}}};
const auto expected = [] {
    Bytes identity;
    for (int i = 0; i < 9; ++i) {
        put(identity, i % 4 == 0);
        put(identity, 1);
    }
    return std::map<unsigned, Bytes>{{254, {0, 0, 0, 0}},
                                     {258, {12, 0}},
                                     {259, {1, 0}},
                                     {262, {35, 128}},
                                     {271, ascii("RaspberryPi")},
                                     {272, ascii("imx477")},
                                     {274, {1, 0}},
                                     {277, {1, 0}},
                                     {305, ascii("PiDNG")},
                                     {339, {1, 0}},
                                     {33421, {2, 0, 2, 0}},
                                     {33422, {1, 0, 2, 1}},
                                     {50706, {1, 4, 0, 0}},
                                     {50707, {1, 0, 0, 0}},
                                     {50713, {2, 0, 2, 0}},
                                     {50714, {0, 1, 0, 1, 0, 1, 0, 1}},
                                     {50717, {255, 15}},
                                     {50723, identity},
                                     {50724, identity},
                                     {50730, {1, 0, 0, 0, 1, 0, 0, 0}},
                                     {50778, {21, 0}}};
}();
} // namespace
const std::array<Bytes, 3> &technical() {
    static const auto values = [] {
        std::array<Bytes, 3> tags;
        for (int32_t v : {3240970, -1537383, -498611, -969244, 1875968, 41555, 55630, -203977, 1056972}) {
            put(tags[0], uint32_t(v));
            put(tags[0], 1000000);
        }
        for (int i = 0; i < 6; ++i)
            put(tags[1], 1);
        tags[2] = ascii("Filmkorn Technical RGB v1");
        return tags;
    }();
    return values;
}
Profile inspect(const Bytes &h, uint64_t size) {
    if (h.size() < 10 || get(h, 0) != 0x002a4949)
        throw Damaged("Invalid DNG header");
    size_t dir = get(h, 4), count = get(h, dir, 2), end = dir + 2 + count * 12 + 4;
    if (dir < 8 || end > h.size())
        throw Damaged("Incomplete tag directory");
    require(!get(h, end - 4), "Multiple image directories");
    std::map<unsigned, uint32_t> at;
    uint32_t idLength = 0;
    std::vector<std::pair<size_t, size_t>> spans{{0, 8}, {dir, end}};
    for (size_t i = 0; i < count; ++i) {
        size_t e = dir + 2 + i * 12;
        auto t = get(h, e, 2), k = get(h, e + 2, 2), n = get(h, e + 4);
        if (at.count(t))
            throw Damaged("Duplicate tag");
        if (t == 700)
            throw std::runtime_error("Embedded XMP settings");
        if (!layout.count(t))
            throw std::runtime_error("Unsupported tag " + std::to_string(t));
        auto [kind, num] = layout.at(t);
        require(k == kind && (num ? n == num : n > 0 && n <= 16), "Unexpected tag encoding");
        if (t == 50781)
            idLength = n;
        size_t len = n * (k <= 2 ? 1 : k == 3 ? 2 : k == 4 ? 4 : 8);
        size_t p = len > 4 ? get(h, e + 8) : e + 8;
        if (p > h.size() || len > h.size() - p)
            throw Damaged("Tag outside header");
        if (len > 4)
            spans.emplace_back(p, p + len);
        at[t] = uint32_t(p);
    }
    // Older PiDNG files omit UniqueCameraModel and store a variable-length timestamp as the ID.
    bool hasModel = at.count(50708) != 0;
    require(at.size() == layout.size() - (hasModel ? 0 : 1), "Incomplete Filmkorn tag set");
    auto val = [&](unsigned t) { return get(h, at.at(t)); };
    uint32_t w = val(256), height = val(257), strip = val(273), length = val(279);
    require((w == 4056 && height == 3040) || (w == 2028 && height == 1520), "Unsupported scan dimensions");
    if (length != w * height * 3 / 2 || strip > h.size() || uint64_t(strip) + length != size)
        throw Damaged("Unexpected picture length or truncated file");
    std::sort(spans.begin(), spans.end());
    size_t limit = 0;
    for (auto [start, stop] : spans) {
        if (start < limit || stop > strip)
            throw Damaged("Overlapping fields");
        limit = stop;
    }
    auto matches = [&](unsigned t, const Bytes &b) {
        return std::equal(b.begin(), b.end(), h.begin() + at.at(t));
    };
    if (hasModel)
        require(matches(50708, cameraModel) && idLength == 16, "Unexpected camera model or raw image ID");
    for (auto &[t, b] : expected)
        if (!matches(t, b))
            throw std::runtime_error("Unsupported value for tag " + std::to_string(t));
    for (unsigned t : {50721, 50728, 33434}) {
        for (unsigned j = 0; j < layout.at(t).second; ++j) {
            auto a = get(h, at[t] + 8 * j), b = get(h, at[t] + 8 * j + 4);
            if (!b || (t == 50721 && b > 0x7fffffff) || (t == 50728 && !a))
                throw Damaged("Invalid fraction in scan metadata");
        }
    }
    const auto &tags = technical();
    bool ready = matches(50936, tags[2]) && matches(50721, tags[0]) && matches(50728, tags[1]);
    require(ready || matches(50936, ascii("PiDNG / PiCamera2 Profile")),
            "Unknown or inconsistent color profile");
    return {w, strip, {at[50721], at[50728], at[50936]}, ready};
}
void Frame::patch(Bytes &bytes, bool restore) const {
    for (size_t i = 0; i < 3; i++) {
        const auto &v = restore ? saved[i] : technical()[i];
        size_t p = profile.pos[i];
        require(v.size() == technical()[i].size() && p <= bytes.size() && v.size() <= bytes.size() - p, "Invalid recovery offset");
        std::copy(v.begin(), v.end(), bytes.begin() + p);
    }
}
Bytes Frame::legacyHeader(const Bytes &h, bool interrupted) const {
    Bytes old = h;
    patch(old, true);
    auto info = inspect(old, size);
    require(info.ready == profile.ready && info.pos == profile.pos && info.strip == profile.strip &&
                info.width == profile.width,
            "Recovery data does not match the scan");
    Bytes edited = old;
    patch(edited, false);
    if (h != old && h != edited) {
        require(interrupted, "Unexpected tag changes");
        for (size_t i = 0; i < h.size(); ++i)
            require(h[i] == old[i] || h[i] == edited[i], "Unknown data in interrupted frame");
    }
    return old;
}

// Canonical length-prefixed records. No host struct layout, pointers or native byte order.
Bytes Roll::encode() const {
    Bytes b;
    b.reserve(frames.size() * 420);
    auto field = [&](const auto &v) {
        put(b, v.size());
        b.insert(b.end(), v.begin(), v.end());
    };
    field(ascii("Filmkorn DNG 1"));
    field(source);
    field(volume);
    field(destination);
    put(b, frames.size());
    for (const auto &f : frames) {
        field(f.name);
        field(f.identity);
        field(f.revision);
        put(b, f.size, 8);
        put(b, f.profile.ready);
        put(b, f.profile.width);
        put(b, f.profile.strip);
        for (auto v : f.profile.pos)
            put(b, v);
        for (const auto &tag : f.saved)
            field(tag);
        for (auto hash : {f.header, f.original, f.output, f.raw})
            field(hash);
    }
    return b;
}
Roll Roll::decode(const Bytes &b) {
    size_t p = 0;
    auto read = [&] {
        auto v = get(b, p);
        p += 4;
        return v;
    };
    auto field = [&](auto &v) {
        size_t n = read();
        require(n <= 4096 && p + n <= b.size(), "Invalid recovery record length");
        v.assign(b.begin() + p, b.begin() + p + n);
        p += n;
    };
    Bytes version;
    field(version);
    require(version == ascii("Filmkorn DNG 1"), "Unknown recovery version");
    Roll roll;
    field(roll.source);
    field(roll.volume);
    field(roll.destination);
    unsigned count = read();
    require(count > 0 && count <= 300000, "Invalid roll length");
    roll.frames.resize(count);
    for (auto &f : roll.frames) {
        field(f.name);
        field(f.identity);
        field(f.revision);
        f.size = read();
        f.size |= uint64_t(read()) << 32;
        f.profile.ready = read() != 0;
        f.profile.width = read();
        f.profile.strip = read();
        for (auto &v : f.profile.pos)
            v = read();
        for (auto &tag : f.saved)
            field(tag);
        for (auto hash : {&f.header, &f.original, &f.output, &f.raw}) {
            Bytes v;
            field(v);
            require(v.size() == hash->size(), "Invalid digest");
            std::copy(v.begin(), v.end(), hash->begin());
        }
    }
    require(p == b.size(), "Unexpected recovery bytes");
    return roll;
}
} // namespace dng
