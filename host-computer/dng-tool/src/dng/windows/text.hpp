#pragma once
#define NOMINMAX
#include <windows.h>
#include <stdexcept>
#include <string>

namespace dng {
inline std::wstring wide(const std::string &text) {
    if (text.empty())
        return {};
    int n = MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.c_str(), -1, nullptr, 0);
    std::wstring result(n, 0);
    if (!n || !MultiByteToWideChar(CP_UTF8, MB_ERR_INVALID_CHARS, text.c_str(), -1, result.data(), n))
        throw std::runtime_error("Invalid UTF-8 path");
    result.pop_back();
    return result;
}
inline std::string utf8(const std::wstring &text) {
    if (text.empty())
        return {};
    int n =
        WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, text.c_str(), -1, nullptr, 0, nullptr, nullptr);
    std::string result(n, 0);
    if (!n || !WideCharToMultiByte(CP_UTF8, WC_ERR_INVALID_CHARS, text.c_str(), -1, result.data(), n, nullptr,
                                   nullptr))
        throw std::runtime_error("Invalid Windows filename");
    result.pop_back();
    return result;
}
} // namespace dng
