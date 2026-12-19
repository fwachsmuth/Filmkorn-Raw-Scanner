#pragma once
#include "../profile.hpp"
#include "text.hpp"
#include <bcrypt.h>
#include <cstdlib>
#include <memory>
#include <set>
#include <utility>
#include <process.h>

namespace dng::files {
using std::string;
using std::to_string;
using std::wstring;
constexpr int readOnly = 0, readWrite = 1, createFlags = 2, journalWrite = 3;
constexpr size_t pathLimit = 1024;
constexpr DWORD shareAll = FILE_SHARE_READ | FILE_SHARE_WRITE | FILE_SHARE_DELETE;

inline void check(bool ok, const string &what, DWORD code = GetLastError()) {
    if (!ok) {
        wchar_t message[512]{};
        FormatMessageW(FORMAT_MESSAGE_FROM_SYSTEM | FORMAT_MESSAGE_IGNORE_INSERTS, nullptr, code, 0, message,
                       512, nullptr);
        throw std::runtime_error(what + " (Windows " + to_string(code) + ") " + utf8(message));
    }
}
inline void boundary(const char *point) {
#ifdef FK_TEST
    const auto stop = std::getenv("FK_STOP"), full = std::getenv("FK_FULL");
    if (stop && string(stop) == point)
        _exit(86);
    if (full && string(full) == point)
        check(false, point, ERROR_DISK_FULL);
#else
    (void)point;
#endif
}
struct Close {
    void operator()(HANDLE h) const { CloseHandle(h); }
};
using Handle = std::unique_ptr<void, Close>;
inline Handle handle(HANDLE h, const string &reason) {
    check(h != INVALID_HANDLE_VALUE && h, reason);
    return Handle(h);
}
struct Status {
    uint64_t st_ino, st_dev;
    int64_t st_size, created, modified, changed;
    DWORD st_nlink, flags;
};
inline Status info(HANDLE fd) {
    BY_HANDLE_FILE_INFORMATION id{};
    FILE_BASIC_INFO times{};
    check(GetFileInformationByHandle(fd, &id) &&
              GetFileInformationByHandleEx(fd, FileBasicInfo, &times, sizeof(times)),
          "Cannot identify item");
    return {(uint64_t(id.nFileIndexHigh) << 32) | id.nFileIndexLow,
            id.dwVolumeSerialNumber,
            (int64_t(id.nFileSizeHigh) << 32) | id.nFileSizeLow,
            times.CreationTime.QuadPart,
            times.LastWriteTime.QuadPart,
            times.ChangeTime.QuadPart,
            id.nNumberOfLinks,
            id.dwFileAttributes};
}
inline bool linked(const Status &s) {
    return s.flags & FILE_ATTRIBUTE_REPARSE_POINT;
}
inline bool isDirectory(const Status &s) {
    return s.flags & FILE_ATTRIBUTE_DIRECTORY;
}
inline bool regular(const Status &s) {
    return !linked(s) && !isDirectory(s) && !(s.flags & FILE_ATTRIBUTE_DEVICE);
}
inline string identity(const Status &s) {
    return to_string(s.st_ino) + ":" + to_string(s.created);
}
inline string revision(const Status &s) {
    return to_string(s.modified) + ":" + to_string(s.changed);
}

inline wstring finalPath(HANDLE fd, DWORD mode = VOLUME_NAME_DOS) {
    DWORD n = GetFinalPathNameByHandleW(fd, nullptr, 0, mode);
    wstring path(n, 0);
    auto size = GetFinalPathNameByHandleW(fd, path.data(), n, mode);
    check(size && size < n, "Cannot identify folder path");
    path.resize(size);
    return path;
}
inline string absolute(HANDLE fd) {
    auto p = finalPath(fd);
    require(p.size() > 6 && p[5] == L':', "Choose a folder on a local drive.");
    std::replace(p.begin(), p.end(), L'\\', L'/');
    string result = utf8(p.substr(4));
    require(result.size() <= 4000, "Folder path is too long");
    return result;
}
inline bool driveRoot(const string &path) {
    return path.size() == 2 && path[1] == ':';
}
inline int64_t copyUnit(HANDLE fd) {
    auto root = wide(absolute(fd)).substr(0, 2) + L"\\";
    DWORD sectors = 0, bytes = 0, free = 0, total = 0;
    check(GetDiskFreeSpaceW(root.c_str(), &sectors, &bytes, &free, &total) && sectors && bytes,
          "Cannot check allocation size");
    return int64_t(sectors) * bytes;
}
inline string comparisonPath(const string &path) {
    auto w = wide(path);
    CharUpperBuffW(w.data(), DWORD(w.size()));
    return utf8(w);
}

// Hold each intermediate directory without delete sharing until the child
// handle is open. Never follow a junction, symlink or cloud placeholder.
struct Path {
    wstring value;
    std::vector<Handle> parents;
    static Handle openDir(const wstring &path, DWORD access = FILE_READ_ATTRIBUTES) {
        auto h = handle(CreateFileW(path.c_str(), access, FILE_SHARE_READ | FILE_SHARE_WRITE, nullptr,
                                    OPEN_EXISTING, FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT,
                                    nullptr),
                        "Cannot open " + utf8(path));
        auto st = info(h.get());
        require(isDirectory(st) && !linked(st), "Choose a regular folder without links.");
        return h;
    }
    Path(HANDLE dir, const string &name) {
        auto p = wide(name);
        std::replace(p.begin(), p.end(), L'/', L'\\');
        if (dir) {
            value = finalPath(dir);
            if (p == L"." || p.empty())
                return;
        } else {
            require(p.size() > 3 && p[1] == L':' && p[2] == L'\\' &&
                        ((p[0] >= 'a' && p[0] <= 'z') || (p[0] >= 'A' && p[0] <= 'Z')),
                    "Choose a scan folder on a local drive.");
            value = L"\\\\?\\" + p.substr(0, 2);
            p.erase(0, 3);
        }
        if (!p.empty() && p.back() == L'\\')
            p.pop_back();
        for (size_t start = 0;;) {
            auto end = p.find(L'\\', start);
            auto leaf = p.substr(start, end - start);
            require(!leaf.empty() && leaf.back() != '.' && leaf.back() != ' ' &&
                        leaf.find_first_of(L":*?") == wstring::npos,
                    "Ambiguous Windows path");
            value += L"\\" + leaf;
            if (end == wstring::npos)
                break;
            parents.push_back(openDir(value));
            start = end + 1;
        }
    }
};
inline Status entry(HANDLE dir, const string &name) {
    Path p(dir, name);
    auto h = handle(CreateFileW(p.value.c_str(), FILE_READ_ATTRIBUTES, shareAll, nullptr, OPEN_EXISTING,
                                FILE_FLAG_BACKUP_SEMANTICS | FILE_FLAG_OPEN_REPARSE_POINT, nullptr),
                    "Cannot inspect " + name);
    return info(h.get());
}
inline bool exists(HANDLE dir, const string &name) {
    Path p(dir, name);
    DWORD a = GetFileAttributesW(p.value.c_str());
    if (a != INVALID_FILE_ATTRIBUTES)
        return true;
    DWORD code = GetLastError();
    check(code == ERROR_FILE_NOT_FOUND || code == ERROR_PATH_NOT_FOUND, "Cannot check " + name, code);
    return false;
}
struct Release {
    void operator()(HANDLE h) const {
        ReleaseMutex(h);
        CloseHandle(h);
    }
};
struct File {
    Handle owner, reader;
    std::unique_ptr<void, Release> guard;
    HANDLE fd = nullptr;
    bool folder = false;
    File() = default;
    explicit File(Handle h) : owner(std::move(h)), fd(owner.get()), folder(true) {}
    File(HANDLE dir, const string &name, int mode) {
        Path p(dir, name);
        DWORD access = GENERIC_READ, share = FILE_SHARE_READ;
        DWORD flags = FILE_FLAG_OPEN_REPARSE_POINT;
        if (mode != readOnly) {
            access |= GENERIC_WRITE;
            flags |= FILE_FLAG_WRITE_THROUGH;
            share = mode == readWrite ? 0 : FILE_SHARE_READ | FILE_SHARE_DELETE;
        }
        owner = handle(CreateFileW(p.value.c_str(), access, share, nullptr,
                                   mode == createFlags ? CREATE_NEW : OPEN_EXISTING, flags, nullptr),
                       "Cannot open " + name);
        fd = owner.get();
        status();
    }
    Status status() const {
        auto s = info(fd);
        require(regular(s) && s.st_nlink == 1, "Expected a regular file without links");
        return s;
    }
    void lock(bool exclusive = true) {
        if (folder) {
            // A writer holds the mutex. Readers hold handles to one named
            // object and take the mutex only while joining the reader set.
            // Process exit releases both, even if a job was interrupted.
            auto st = info(fd);
            auto key = wide("Global\\FilmkornDNG-" + to_string(st.st_dev) + "-" + to_string(st.st_ino));
            auto h = handle(CreateMutexW(nullptr, FALSE, key.c_str()), "Cannot lock folder");
            auto wait = WaitForSingleObject(h.get(), 100);
            require(wait == WAIT_OBJECT_0 || wait == WAIT_ABANDONED, "Folder is busy");
            std::unique_ptr<void, Release> gate(h.release());
            auto readers = key + L"-readers";
            if (exclusive) {
                Handle active(OpenEventW(SYNCHRONIZE, FALSE, readers.c_str()));
                auto code = GetLastError();
                require(!active && code == ERROR_FILE_NOT_FOUND, "Folder is busy");
                guard = std::move(gate);
            } else {
                reader = handle(CreateEventW(nullptr, TRUE, FALSE, readers.c_str()), "Cannot lock folder");
            }
        } else {
            OVERLAPPED at{};
            check(LockFileEx(fd, LOCKFILE_FAIL_IMMEDIATELY | (exclusive ? LOCKFILE_EXCLUSIVE_LOCK : 0), 0,
                             MAXDWORD, MAXDWORD, &at),
                  "Frame is busy");
        }
    }
    void sync(bool = false) const {
        // Windows publication uses write-through moves. FlushFileBuffers
        // applies to the writable file handle, not its parent directory.
        if (!folder)
            check(FlushFileBuffers(fd), "Cannot save changes");
    }
    Bytes read(size_t n) const {
        Bytes data(n);
        DWORD got = 0;
        LARGE_INTEGER zero{};
        check(SetFilePointerEx(fd, zero, nullptr, FILE_BEGIN) &&
                  ReadFile(fd, data.data(), DWORD(n), &got, nullptr),
              "Read failed");
        if (got != n)
            throw Damaged("Truncated file");
        return data;
    }
    void write(const Bytes &data, size_t offset = 0) const {
        LARGE_INTEGER at{};
        at.QuadPart = offset;
        DWORD n = DWORD(data.size()), written = 0;
#ifdef FK_TEST
        bool torn = offset && offset < 4096 && std::getenv("FK_TORN");
        if (torn)
            n /= 2;
#endif
        check(SetFilePointerEx(fd, at, nullptr, FILE_BEGIN) &&
                  WriteFile(fd, data.data(), n, &written, nullptr) && written == n,
              "Write failed");
#ifdef FK_TEST
        if (torn)
            _exit(86);
#endif
    }
};
inline bool opened(const File &f) {
    return bool(f.owner);
}
inline File directory(const string &name, HANDLE parent = nullptr) {
    Path p(parent, name);
    return File(Path::openDir(p.value));
}
inline File make(HANDLE dir, const string &name) {
    Path p(dir, name);
    check(CreateDirectoryW(p.value.c_str(), nullptr), "Cannot create " + name);
    return File(Path::openDir(p.value));
}
inline void beforeFolderMove(File &folder, File *record = nullptr) {
    if (record)
        *record = File();
    folder = File();
}
inline void publish(HANDLE from, const string &old, HANDLE to, const string &name) {
    Path source(from, old), target(to, name);
    check(MoveFileExW(source.value.c_str(), target.value.c_str(), MOVEFILE_WRITE_THROUGH),
          "Cannot safely publish " + name);
}
inline Status afterWrite(File &file, HANDLE root, const string &name) {
    // NTFS can defer the final timestamps until the last writer closes.
    auto before = file.status();
    file = File();
    file = File(root, name, readOnly);
    auto after = file.status();
    require(identity(before) == identity(after) && before.st_size == after.st_size, "Frame replaced");
    return after;
}
inline bool writable(HANDLE dir, const string &name) {
    Path p(dir, name);
    HANDLE h = CreateFileW(p.value.c_str(), GENERIC_READ | GENERIC_WRITE, 0, nullptr, OPEN_EXISTING,
                           FILE_FLAG_OPEN_REPARSE_POINT, nullptr);
    if (h == INVALID_HANDLE_VALUE)
        return false;
    CloseHandle(h);
    return true;
}
inline int64_t space(HANDLE fd) {
    auto path = finalPath(fd);
    auto access = Path::openDir(path, FILE_ADD_FILE | FILE_ADD_SUBDIRECTORY);
    ULARGE_INTEGER available{};
    check(GetDiskFreeSpaceExW(path.c_str(), &available, nullptr, nullptr), "Cannot check disk space");
    return int64_t(available.QuadPart);
}
inline bool exfat(HANDLE fd) {
    wchar_t fs[64]{};
    check(GetVolumeInformationByHandleW(fd, nullptr, 0, nullptr, nullptr, nullptr, fs, 64),
          "Cannot identify filesystem");
    return wstring(fs) == L"exFAT";
}
inline void originalStorage(HANDLE fd) {
    wchar_t fs[64]{};
    auto drive = wide(absolute(fd)).substr(0, 2) + L"\\";
    auto type = GetDriveTypeW(drive.c_str());
    require((type == DRIVE_FIXED || type == DRIVE_REMOVABLE) &&
                GetVolumeInformationByHandleW(fd, nullptr, 0, nullptr, nullptr, nullptr, fs, 64) &&
                (wstring(fs) == L"NTFS" || wstring(fs) == L"exFAT"),
            "In-place changes require a local NTFS or exFAT disk.");
}
inline string volume(HANDLE fd, bool strict) {
    auto st = info(fd);
    string id;
    try {
        auto path = finalPath(fd, VOLUME_NAME_GUID);
        auto end = path.find(L'}');
        require(end != wstring::npos && st.st_ino, "No stable volume identity");
        id = utf8(path.substr(0, end + 1));
    } catch (const std::exception &) {
        require(!strict, "No stable volume identity. Choose a corrected copy.");
        id = absolute(fd).substr(0, 2);
    }
    return id + ":" + to_string(st.st_dev) + ":" + identity(st);
}
inline int64_t allocation(const File &folder, const File &record) noexcept {
    FILE_STANDARD_INFO a{}, b{};
    if (!GetFileInformationByHandleEx(folder.fd, FileStandardInfo, &a, sizeof(a)) ||
        !GetFileInformationByHandleEx(record.fd, FileStandardInfo, &b, sizeof(b)))
        return -1;
    return a.AllocationSize.QuadPart + b.AllocationSize.QuadPart;
}
inline string uid() {
    GUID id{};
    wchar_t name[39]{};
    require(SUCCEEDED(CoCreateGuid(&id)) && StringFromGUID2(id, name, 39), "Cannot create a unique name");
    return utf8(wstring(name + 1, 36));
}
inline Digest digest(const uint8_t *p, size_t size) {
    Digest d{};
    require(BCryptHash(BCRYPT_SHA256_ALG_HANDLE, nullptr, 0, const_cast<PUCHAR>(p), ULONG(size), d.data(),
                       ULONG(d.size())) == 0,
            "SHA-256 failed");
    return d;
}
template <class Visit> void list(HANDLE dir, Visit visit) {
    WIN32_FIND_DATAW data{};
    auto path = finalPath(dir) + L"\\*";
    HANDLE first = FindFirstFileExW(path.c_str(), FindExInfoBasic, &data, FindExSearchNameMatch, nullptr,
                                    FIND_FIRST_EX_LARGE_FETCH);
    if (first == INVALID_HANDLE_VALUE && GetLastError() == ERROR_FILE_NOT_FOUND)
        return;
    check(first != INVALID_HANDLE_VALUE, "Cannot read folder");
    std::unique_ptr<void, decltype(&FindClose)> cursor(first, FindClose);
    do {
        auto name = utf8(data.cFileName);
        if (name != "." && name != ".." && name != ".DS_Store")
            visit(name);
    } while (FindNextFileW(first, &data));
    DWORD error = GetLastError();
    check(error == ERROR_NO_MORE_FILES, "Folder read failed", error);
}
} // namespace dng::files
