#pragma once
#include "profile.hpp"
#include <CommonCrypto/CommonDigest.h>
#include <cerrno>
#include <cstdlib>
#include <cstring>
#include <dirent.h>
#include <memory>
#include <set>
#include <sys/attr.h>
#include <sys/file.h>
#include <sys/mount.h>
#include <sys/stat.h>
#include <unistd.h>
#include <utility>
#include <uuid/uuid.h>

namespace dng::files {
using std::string;
using std::to_string;

inline void check(bool ok, const string &what) {
    if (!ok) {
        int e = errno;
        throw std::runtime_error(what + " — " + std::strerror(e));
    }
}
inline void boundary(const char *point) {
#ifdef FK_TEST
    const char *fail = std::getenv("FK_STOP");
    if (fail && string(fail) == point)
        _exit(86);
    fail = std::getenv("FK_FULL");
    if (fail && string(fail) == point) {
        errno = ENOSPC;
        check(false, point);
    }
#else
    (void)point;
#endif
}
struct File {
    int fd = -1;
    File() = default;
    File(int dir, const string &path, int flags) {
        fd = openat(dir, path.c_str(), flags | O_NOFOLLOW_ANY | O_CLOEXEC | O_NONBLOCK, 0600);
        check(fd != -1, "Cannot open " + path);
    }
    File(File &&other) noexcept : fd(std::exchange(other.fd, -1)) {}
    File &operator=(File &&other) noexcept {
        std::swap(fd, other.fd);
        return *this;
    }
    ~File() {
        if (fd >= 0)
            close(fd);
    }
    void lock(bool exclusive = true) const {
        check(flock(fd, (exclusive ? LOCK_EX : LOCK_SH) | LOCK_NB) == 0, "Folder or frame is busy");
    }
    struct stat status() const {
        struct stat st{};
        check(fstat(fd, &st) == 0, "Cannot check file");
        require(S_ISREG(st.st_mode) && st.st_nlink == 1, "Expected a regular file without links");
        return st;
    }
    void sync(bool durable = false) const {
        check(fsync(fd) == 0, "Cannot save changes");
        if (durable)
            check(fcntl(fd, F_FULLFSYNC) == 0, "Full disk flush failed");
    }
    Bytes read(size_t n) const {
        Bytes data(n);
        for (size_t p = 0; p < n;) {
            auto k = pread(fd, data.data() + p, n - p, off_t(p));
            if (k < 0 && errno == EINTR)
                continue;
            check(k >= 0, "Read failed");
            if (!k)
                throw Damaged("Truncated file");
            p += size_t(k);
        }
        return data;
    }
    void write(const Bytes &data, size_t offset = 0) const {
        for (size_t p = 0; p < data.size();) {
            size_t len = data.size() - p;
#ifdef FK_TEST
            if (offset && offset < 4096 && !p && std::getenv("FK_TORN"))
                len /= 2;
#endif
            auto n = pwrite(fd, data.data() + p, len, off_t(offset + p));
            if (n < 0 && errno == EINTR)
                continue;
            check(n > 0, "Write failed");
            p += size_t(n);
#ifdef FK_TEST
            if (offset && offset < 4096 && std::getenv("FK_TORN"))
                _exit(86);
#endif
        }
    }
};
inline File directory(const string &path, int parent = AT_FDCWD) {
    return File(parent, path, O_RDONLY | O_DIRECTORY);
}
inline bool exists(int dir, const string &path) {
    struct stat st{};
    if (fstatat(dir, path.c_str(), &st, AT_SYMLINK_NOFOLLOW) == 0)
        return true;
    check(errno == ENOENT, "Cannot check " + path);
    return false;
}
inline File make(int dir, const string &path) {
    check(mkdirat(dir, path.c_str(), 0700) == 0, "Cannot create " + path);
    return directory(path, dir);
}
inline void publish(int from, const string &old, int to, const string &name) {
    check(renameatx_np(from, old.c_str(), to, name.c_str(), RENAME_EXCL) == 0,
          "Cannot safely publish " + name);
}
inline string uid() {
    uuid_t u;
    uuid_generate_random(u);
    char buf[37];
    uuid_unparse_lower(u, buf);
    return buf;
}
inline string stamp(timespec t) {
    return to_string(t.tv_sec) + "." + to_string(t.tv_nsec);
}
inline string identity(const struct stat &st) {
    return to_string(st.st_ino) + ":" + stamp(st.st_birthtimespec);
}
inline string revision(const struct stat &st) {
    return stamp(st.st_mtimespec) + ":" + stamp(st.st_ctimespec);
}
inline struct stat info(int fd) {
    struct stat st{};
    check(fstat(fd, &st) == 0, "Cannot identify folder");
    return st;
}
inline struct statfs disk(int fd) {
    struct statfs s{};
    check(fstatfs(fd, &s) == 0, "Cannot check disk");
    return s;
}
inline int64_t space(int fd) {
    auto s = disk(fd);
    require(!(s.f_flags & MNT_RDONLY) && faccessat(fd, ".", W_OK, 0) == 0, "Folder is read-only");
    return int64_t(s.f_bavail) * s.f_bsize;
}
inline string volume(int fd, bool strict) {
    struct attrlist attrs{};
    attrs.bitmapcount = ATTR_BIT_MAP_COUNT;
    attrs.volattr = ATTR_VOL_INFO | ATTR_VOL_UUID;
    struct {
        uint32_t length;
        uuid_t uuid;
    } result{};
    if (fgetattrlist(fd, &attrs, &result, sizeof result, 0) != 0 || result.length != sizeof result ||
        uuid_is_null(result.uuid)) {
        require(!strict, "No stable volume identity. Choose a corrected copy.");
        return string(disk(fd).f_mntfromname) + ":" + identity(info(fd));
    }
    char id[37];
    uuid_unparse_lower(result.uuid, id);
    return string(id) + ":" + identity(info(fd));
}
inline string absolute(int fd) {
    char p[PATH_MAX];
    check(fcntl(fd, F_GETPATH, p) == 0, "Cannot identify folder path");
    return p;
}
inline Digest digest(const uint8_t *p, size_t size) {
    Digest d{};
    require(size <= UINT32_MAX && CC_SHA256(p, CC_LONG(size), d.data()), "Hash failed");
    return d;
}
template <class Visit> void list(int dir, Visit visit) {
    auto handle = directory(".", dir);
    std::unique_ptr<DIR, decltype(&closedir)> entries(fdopendir(handle.fd), closedir);
    check(bool(entries), "Cannot read folder");
    handle.fd = -1;
    while (true) {
        errno = 0;
        auto e = readdir(entries.get());
        if (!e) {
            check(!errno, "Folder read failed");
            break;
        }
        string name(e->d_name);
        if (name != "." && name != ".." && name != ".DS_Store")
            visit(name);
    }
}

using Status = struct stat;
constexpr int readOnly = O_RDONLY, readWrite = O_RDWR, journalWrite = O_RDWR,
              createFlags = O_CREAT | O_EXCL | O_RDWR;
constexpr size_t pathLimit = PATH_MAX;
inline bool linked(const Status &s) {
    return S_ISLNK(s.st_mode);
}
inline bool regular(const Status &s) {
    return S_ISREG(s.st_mode);
}
inline bool isDirectory(const Status &s) {
    return S_ISDIR(s.st_mode);
}
inline Status entry(int dir, const string &name) {
    Status st{};
    check(fstatat(dir, name.c_str(), &st, AT_SYMLINK_NOFOLLOW) == 0, "Cannot inspect " + name);
    return st;
}
inline bool writable(int dir, const string &name) {
    return faccessat(dir, name.c_str(), W_OK, 0) == 0;
}
inline bool exfat(int fd) {
    return string(disk(fd).f_fstypename) == "exfat";
}
inline void originalStorage(int fd) {
    auto fs = disk(fd);
    require((string(fs.f_fstypename) == "apfs" || string(fs.f_fstypename) == "exfat") &&
                (fs.f_flags & MNT_LOCAL),
            "In-place changes require a local APFS or exFAT disk.");
}
inline bool driveRoot(const string &) {
    return false;
}
inline int64_t copyUnit(int fd) {
    require(!exfat(fd), "Choose an APFS copy destination. This Mac cannot safely publish copies on exFAT.");
    return 1;
}
inline string comparisonPath(const string &path) {
    return path;
}
inline void beforeFolderMove(File &, File * = nullptr) {}
inline Status afterWrite(File &file, int, const string &) {
    return file.status();
}
inline bool opened(const File &file) {
    return file.fd >= 0;
}
inline int64_t allocation(const File &folder, const File &record) noexcept {
    struct stat dir{}, file{}, finder{};
    if (fstat(folder.fd, &dir) || fstat(record.fd, &file))
        return -1;
    auto blocks = dir.st_blocks + file.st_blocks;
    if (fstatat(folder.fd, ".DS_Store", &finder, AT_SYMLINK_NOFOLLOW) == 0)
        blocks += finder.st_blocks;
    else if (errno != ENOENT)
        return -1;
    return blocks * 512;
}
} // namespace dng::files
