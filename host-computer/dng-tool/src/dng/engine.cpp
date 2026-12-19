#include "api.h"
#ifdef _WIN32
#include "windows/files.hpp"
#else
#include "mac_files.hpp"
#endif
#include <atomic>
#include <chrono>
#include <map>
#include <string_view>

namespace dng::files {
constexpr char recovery[] = "Filmkorn Recovery";
constexpr char copyRecord[] = "Filmkorn Copy.fkc";
constexpr char pendingCopy[] = "Filmkorn Copy Incomplete.fkc";
constexpr char staging[] = "Filmkorn Incomplete";
inline Digest digest(const Bytes &b) {
    return digest(b.data(), b.size());
}
inline string hex(const Digest &d) {
    string s;
    for (auto byte : d) {
        const char *a = "0123456789abcdef";
        s += a[byte >> 4];
        s += a[byte & 15];
    }
    return s;
}
inline string lower(string s) {
    for (char &c : s)
        if (c >= 'A' && c <= 'Z')
            c = char(c + 32);
    return s;
}
inline bool ends(const string &s, const string &suffix) {
    return s.size() >= suffix.size() && s.compare(s.size() - suffix.size(), suffix.size(), suffix) == 0;
}
inline string parent(const string &path) {
    auto pos = path.rfind('/');
    return pos == string::npos ? "" : path.substr(0, pos);
}
constexpr int64_t reserve = 16 * 1024 * 1024;
constexpr size_t maxFrames = 300000;

struct Journal {
    File folder, record;
    string name, checksum;
    char phase = '-'; // C/R in progress, c/r complete
    int active = -1;
    bool pending() const { return phase == 'C' || phase == 'R'; }
    // Measure allocated storage after the flush. A display-only stat failure
    // must not turn a verified conversion into a failed operation.
    int64_t allocatedBytes() const noexcept { return allocation(folder, record); }
    string label(char op, int index) const {
        string label = checksum + "." + op + "." + to_string(index + 1);
        return label + "." + hex(digest(Bytes(label.begin(), label.end()))).substr(0, 16);
    }
    // exFAT does not provide stable rename identities or a portable exclusive
    // rename. Keep the manifest fixed and alternate two independent slots.
    static constexpr size_t block = 4096;
    bool fixed = false;
    uint64_t generation = 0;
    string signature() const { return name + "/" + to_string(generation) + "/" + label(phase, active); }
    Bytes slot(uint64_t seq, char op, int index) const {
        Bytes data(block, 0);
        auto value = to_string(seq) + "." + label(op, index);
        std::copy(value.begin(), value.end(), data.begin());
        auto hash = digest(data.data(), block - 32);
        std::copy(hash.begin(), hash.end(), data.end() - 32);
        return data;
    }
    void readSlots(const Bytes &data) {
        bool valid = false;
        for (size_t i = 0; i < 2; ++i) {
            const auto start = data.begin() + i * block;
            auto hash = digest(&*start, block - 32);
            if (!std::equal(hash.begin(), hash.end(), start + block - 32))
                continue;
            string s(start, start + 128);
            auto dot = s.find('.');
            require(dot < 21 && dot + 68 < s.size(), "Invalid recovery checkpoint");
            auto seq = std::stoull(s.substr(0, dot));
            char op = s[dot + 66];
            int number = std::stoi(s.substr(dot + 68));
            require(number >= 0 && number <= int(maxFrames) && (seq & 1) == i &&
                        (op == 'C' || op == 'R' || ((op == 'c' || op == 'r') && !number)),
                    "Invalid recovery checkpoint");
            auto expected = slot(seq, op, number - 1);
            require(std::equal(expected.begin(), expected.end(), start), "Mismatched recovery checkpoint");
            if (!valid || seq > generation) {
                generation = seq;
                phase = op;
                active = number - 1;
                valid = true;
            }
        }
        require(valid, "No intact recovery checkpoint. Preserve this folder.");
    }
    string savedRevision;
    void verify(const Bytes &data) const {
        require(record.status().st_size == int64_t(data.size()) && record.read(data.size()) == data,
                "Recovery verification failed. Preserve the recovery folder.");
    }
    void create(const File &root, Bytes data) {
        require(data.size() <= 256 * 1024 * 1024 - block * 2, "Recovery is too large. Select fewer folders.");
        fixed = exfat(root.fd);
        string tmp = fixed ? recovery : ".Filmkorn-" + uid();
        checksum = hex(digest(data));
        name = fixed ? checksum + ".fkx" : label('C', -1);
        if (fixed) {
            data.insert(data.begin(), block * 2, 0);
            auto first = slot(0, 'C', -1);
            std::copy(first.begin(), first.end(), data.begin());
        }
        folder = make(root.fd, tmp);
        record = File(folder.fd, name, createFlags);
        record.write(data);
        boundary("record");
        folder.sync();
        record.sync(true);
        verify(data);
        auto folderId = info(folder.fd).st_ino;
        beforeFolderMove(folder, &record);
        if (!fixed)
            publish(root.fd, tmp, root.fd, recovery);
        root.sync();
        auto reopened = directory(recovery, root.fd);
        require(info(reopened.fd).st_ino == folderId, "Recovery folder changed");
        folder = std::move(reopened);
        record = File(folder.fd, name, journalWrite);
        record.sync(true);
        boundary("published");
        verify(data);
        savedRevision = revision(record.status());
        phase = 'C';
    }
    Roll load(const File &root, bool writing) {
        folder = directory(recovery, root.fd);
        require(info(folder.fd).st_dev == info(root.fd).st_dev, "Recovery is on another disk");
        fixed = exfat(root.fd);
        string appleDouble;
        list(folder.fd, [&](string entry) {
            if (fixed && entry.rfind("._", 0) == 0) {
                File metadata(folder.fd, entry, readOnly);
                require(appleDouble.empty() && metadata.status().st_size >= 4 &&
                            metadata.read(4) == Bytes{0, 5, 22, 7},
                        "Ambiguous recovery metadata");
                appleDouble = entry.substr(2);
                return;
            }
            require(name.empty(), "Ambiguous recovery folder");
            name = entry;
        });
        require(appleDouble.empty() || appleDouble == name, "Unmatched recovery metadata");
        require(!name.empty(), "Missing recovery record");
        if (!fixed)
            require(name.size() > 67 && name[64] == '.' && name[66] == '.',
                    "Missing or invalid recovery record");
        record = File(folder.fd, name, writing ? journalWrite : readOnly);
        auto st = record.status();
        savedRevision = revision(st);
        auto n = st.st_size;
        require(n > 0 && n <= 256 * 1024 * 1024, "Invalid recovery size");
        auto data = record.read(size_t(n));
        if (fixed) {
            require(data.size() > block * 2, "Incomplete recovery file");
            checksum = hex(digest(data.data() + block * 2, data.size() - block * 2));
            require(name == checksum + ".fkx", "Damaged recovery data. Preserve this folder.");
            readSlots(data);
            data.erase(data.begin(), data.begin() + block * 2);
        } else {
            checksum = hex(digest(data));
            phase = name[65];
            size_t used = 0;
            int number = std::stoi(name.substr(67), &used);
            require(number >= 0 && number <= int(maxFrames) && used + 84 == name.size(), "Unknown operation");
            active = number - 1;
            require(name == label(phase, active) &&
                        (pending() || ((phase == 'c' || phase == 'r') && active == -1)),
                    "Damaged recovery data. Preserve this folder and use your backup.");
        }
        auto saved = Roll::decode(data);
        require(active < int(saved.frames.size()), "Unknown recovery frame");
        return saved;
    }
    void move(const File &root, char op, int index) {
        auto checkDir = directory(recovery, root.fd);
        require(info(checkDir.fd).st_ino == info(folder.fd).st_ino, "Recovery folder changed");
        auto st = entry(folder.fd, name);
        require(regular(st) && st.st_nlink == 1 && st.st_ino == record.status().st_ino &&
                    revision(st) == savedRevision,
                "Recovery record changed");
        auto next = label(op, index);
        if (fixed) {
            require(generation < UINT64_MAX, "Invalid recovery generation");
            ++generation;
            auto bytes = slot(generation, op, index);
            size_t offset = (generation & 1) * block;
#ifdef FK_TEST
            if (std::getenv("FK_SLOT")) {
                record.write(Bytes(bytes.begin(), bytes.begin() + 128), offset);
                _exit(86);
            }
#endif
            record.write(bytes, offset);
            record.sync(true);
            auto readback = record.read(block * 2);
            require(std::equal(bytes.begin(), bytes.end(), readback.begin() + offset),
                    "Recovery checkpoint verification failed");
        } else if (next != name)
            publish(folder.fd, name, folder.fd, next);
        if (!fixed) {
            folder.sync();
            record.sync(true);
        }
        savedRevision = revision(record.status());
        phase = op;
        active = index;
        if (!fixed)
            name = next;
    }
};

struct Job {
    std::atomic<bool> cancel{false};
    FKProgress callback = nullptr;
    void *user = nullptr;
    FKResult report{};
    Roll roll;
    string error, issues, limit, selected, signature, checkedDestination;
    bool valid = false, checkContents = false;
    using Clock = std::chrono::steady_clock;
    Clock::time_point last{};
    void tick(const char *stage, int n, int total, const string &name = {}) {
        if (cancel.load())
            throw std::runtime_error("Cancelled");
        auto now = Clock::now();
        if (callback &&
            ((n == 0 && total >= 0) || n == total || now - last > std::chrono::milliseconds(75))) {
            callback(user, stage, n, total, name.c_str());
            last = now;
        }
    }
    void problem(const string &s, bool damaged = false) {
        if (damaged)
            ++report.damaged;
        else
            ++report.unsupported;
        if (issues.size() < 250000)
            issues += s + "\n";
        else if (!ends(issues, "…\n"))
            issues += "…\n";
    }
    std::vector<string> names(const File &root, bool preflight, bool outputs = false) {
        std::vector<string> found;
        std::vector<string> dirs{""};
        const auto device = info(root.fd).st_dev;
        auto reject = [&](const string &text) {
            if (preflight)
                problem(text);
            else
                throw std::runtime_error(text);
        };
        size_t visited = 0;
        tick("Finding frames", 0, 0);
        while (!dirs.empty()) {
            auto path = dirs.back();
            dirs.pop_back();
            auto dir = directory(path.empty() ? "." : path, root.fd);
            require(info(dir.fd).st_dev == device, "Subfolder is on another disk: " + path);
            list(dir.fd, [&](const string &leaf) {
                string name = path + leaf;
                if (++visited > 1000000)
                    throw std::runtime_error("Too many entries. Select a smaller folder.");
                tick("Finding frames", int(found.size()), -1, name);
                auto st = entry(dir.fd, leaf);
                auto key = lower(leaf);
                if (linked(st))
                    return reject(name + " — linked item");
                if (key == lower(recovery)) {
                    if (!path.empty() || leaf != recovery || outputs)
                        reject(name + " — check this recovery set separately");
                    return;
                }
                if (key == lower(staging) || key == lower(copyRecord) || key == lower(pendingCopy)) {
                    reject(name + " — select a source scan, not a copy workspace");
                    return;
                }
                if (isDirectory(st)) {
                    if (ends(key, ".dng"))
                        return reject(name + " — folder with a DNG name");
                    // An abandoned, unpublished journal is safe to leave alone.
                    // Traverse it like any other directory so no DNG is hidden.
                    if (preflight && !report.recursive) {
                        ++report.subfolders;
                        if (leaf == "frames" && st.st_dev == device)
                            report.useFramesChild = 1;
                    }
                    if (report.recursive)
                        dirs.push_back(name + "/");
                    else if (outputs)
                        reject(name + " — extra output directory");
                    return;
                }
                if (ends(key, ".xmp") || ends(key, ".dop") || ends(key, ".pp3"))
                    return reject(name + " — conflicting sidecar");
                if (leaf.rfind("._", 0) == 0) {
                    if (ends(key, ".dng")) {
                        if (!regular(st) || st.st_size < 4)
                            return reject(name + " — ambiguous hidden DNG");
                        File metadata(dir.fd, leaf, readOnly);
                        if (metadata.read(4) != Bytes{0, 5, 22, 7})
                            reject(name + " — ambiguous hidden DNG");
                    }
                    return;
                }
                if (!ends(key, ".dng")) {
                    if (outputs)
                        reject(name + " — unrelated file in output");
                    return;
                }
                if (!regular(st) || st.st_nlink != 1)
                    return reject(name + " — linked or irregular file");
                require(found.size() < maxFrames, "Select at most 300,000 frames per batch");
                require(name.size() < pathLimit, "Folder path is too long");
                found.push_back(name);
            });
        }
        // Keep all frames of a single sequence together even when another
        // directory's name sorts between two of the frame numbers.
        auto folder = [](std::string_view s) { return s.substr(0, s.rfind('/') + 1); };
        std::sort(found.begin(), found.end(), [&](const string &a, const string &b) {
            auto left = folder(a), right = folder(b);
            return left == right ? a < b : left < right;
        });
        return found;
    }
    void matchNames(const std::vector<string> &files) const {
        require(files.size() == roll.frames.size(), "Frame count changed. Check the folder again.");
        for (size_t i = 0; i < files.size(); ++i)
            require(files[i] == roll.frames[i].name, "Different frame list at " + files[i]);
    }
    void same(const Frame &f, const Status &st, bool unchanged = true) const {
        require(f.identity == identity(st) && uint64_t(st.st_size) == f.size &&
                    (!unchanged || f.revision == revision(st)),
                f.name + " changed. Check the folder again.");
    }
    string sourceKey() const { return selected + (report.recursive ? "/**" : ""); }
    void validateRoot(const File &root) const {
        require(absolute(root.fd) == selected && volume(root.fd, false) == roll.volume &&
                    roll.source == sourceKey(),
                "Wrong source path, volume or folder identity");
    }
    // A recursive writer locks the selection root exclusively. Descendant jobs
    // take shared ancestor locks, so the two cannot edit overlapping selections.
    // Keep these locks for the complete check / operation, including publication.
    std::vector<File> guardTree(const File &root) {
        std::vector<File> held;
        auto device = info(root.fd).st_dev;
        auto path = absolute(root.fd);
        // Discovery only sees children. A partial batch can also be opened
        // directly, at the staging directory or at a roll below it.
        require((lower(path) + "/").find("/" + lower(staging) + "/") == string::npos,
                "Incomplete copy. Select the original scan and the same destination to resume.");
        while (!(path = parent(path)).empty()) {
            if (driveRoot(path))
                break;
            auto dir = directory(path);
            if (info(dir.fd).st_dev != device)
                break;
            dir.lock(false);
            require(!exists(dir.fd, pendingCopy),
                    "Incomplete copy. Select the original scan and the same destination to resume.");
            require(!exists(dir.fd, recovery), "Select the folder containing the recovery data: " + path);
            held.push_back(std::move(dir));
        }
        return held;
    }
    void scan(const string &path, bool recursive) {
        valid = false;
        report = {};
        roll = {};
        limit.clear();
        issues.clear();
        signature.clear();
        checkedDestination.clear();
        File root = directory(path);
        root.lock(false);
        auto ancestors = guardTree(root);
        selected = absolute(root.fd);
        require(selected != "/", "Select a scan folder");
        report.recursive = recursive;
        Journal journal;
        bool existing = exists(root.fd, recovery);
        // exFAT can hide a same-size edit in one timestamp tick. Pin all
        // bytes on the first scan, before the user confirms an operation.
        checkContents = !existing && exfat(root.fd);
        if (existing) {
            roll = journal.load(root, false);
            report.recoveryBytes = journal.allocatedBytes();
            report.recursive = ends(roll.source, "/**");
            validateRoot(root);
            signature = journal.signature();
            report.pending = journal.pending();
            report.recovery = journal.phase == 'c' ? 1 : journal.phase == 'r' ? 2 : 3;
        } else {
            roll.source = sourceKey();
            roll.volume = volume(root.fd, false);
        }
        auto files = names(root, true);
        report.total = int(files.size());
        if (existing)
            matchNames(files);
        else
            roll.frames.resize(files.size());
        report.noFrames = files.empty() && issues.empty();
        // Only offer the standard roll layout when the selection is unambiguous.
        // The UI performs a fresh check rooted at this child before any action.
        report.useFramesChild =
            report.noFrames && !existing && report.subfolders == 1 && report.useFramesChild;
        require(!report.noFrames,
                report.subfolders
                    ? "Choose a roll or turn on Include subfolders to check the whole collection."
                    : "Choose a scan folder containing DNG files.");
        try {
            originalStorage(root.fd);
            volume(root.fd, true);
            require(space(root.fd) >= reserve + int64_t(files.size()) * 1024, "Insufficient recovery space.");
        } catch (const std::exception &e) {
            limit = e.what();
        }
        std::set<string> unique, folders;
        string folder, previous;
        uint32_t width = 0;
        bool ready = false;
        tick("Checking frames", 0, int(files.size()));
        for (size_t i = 0; i < files.size(); ++i) {
            auto &name = files[i];
            auto &f = roll.frames[i];
            auto dir = parent(name);
            bool first = i == 0 || folder != dir;
            if (first) {
                ++report.folders;
                folder = dir;
                width = 0;
            }
            try {
                if (first)
                    require(folders.insert(lower(dir)).second, "Folder name collision");
                require(unique.insert(lower(name)).second, "Filename collision");
                if (!first) {
                    auto number = [](const string &s) {
                        size_t p = s.size() - 4, q = p;
                        while (q && s[q - 1] >= '0' && s[q - 1] <= '9')
                            --q;
                        require(q < p && p - q <= 16, "Use numbered DNG filenames");
                        return std::make_pair(s.substr(0, q), std::stoull(s.substr(q, p - q)));
                    };
                    auto a = number(previous), b = number(name);
                    require(a.first == b.first && previous.size() == name.size() && a.second + 1 == b.second,
                            "Mixed names or missing frame after " + previous);
                }
                File file(root.fd, name, readOnly);
                auto st = file.status();
                if (st.st_size < 4096)
                    throw Damaged("Truncated DNG");
                Bytes h = file.read(4096);
                if (existing) {
                    same(f, st, false);
                    const bool interrupted = journal.pending() && journal.active == int(i);
                    auto legacy = f.legacyHeader(h, interrupted);
                    require(digest(legacy) == f.header, "Header differs from recovery record");
                    Bytes edited = legacy;
                    f.patch(edited, false);
                    require(journal.pending() || h == (journal.phase == 'c' ? edited : legacy),
                            "Unexpected tag changes");
                    file.lock(false);
                    auto bytes = file.read(size_t(f.size));
                    require(std::equal(h.begin(), h.end(), bytes.begin()), "Frame changed");
                    // Validate both endpoints and the RAW strip, including a
                    // recoverable partial tag write on the one active frame.
                    hashes(f, bytes, false, interrupted);
                    require(revision(file.status()) == revision(st), "Frame changed");
                    if (h != legacy)
                        ++report.restoreCount;
                    if (h == edited)
                        ++report.ready;
                    else
                        ++report.eligible;
                } else {
                    f.name = name;
                    f.identity = identity(st);
                    f.size = uint64_t(st.st_size);
                    f.profile = inspect(h, f.size);
                    f.header = digest(h);
                    if (checkContents) {
                        file.lock(false);
                        auto bytes = file.read(size_t(f.size));
                        require(std::equal(h.begin(), h.end(), bytes.begin()), "Frame changed");
                        f.original = digest(bytes);
                    }
                    for (size_t t = 0; t < 3; ++t) {
                        auto begin = h.begin() + f.profile.pos[t];
                        f.saved[t].assign(begin, begin + technical()[t].size());
                    }
                    if (f.profile.ready)
                        ++report.ready;
                    else
                        ++report.eligible;
                }
                f.revision = revision(st);
                file = File();
                if (!f.profile.ready) {
                    ++report.targets;
                    if (limit.empty() && !writable(root.fd, name))
                        limit = name + " is read-only.";
                }
                if (!width) {
                    width = f.profile.width;
                    ready = f.profile.ready;
                }
                if (width != f.profile.width || ready != f.profile.ready) {
                    if (f.profile.ready)
                        --report.ready;
                    else
                        --report.eligible;
                    problem(name + " — mixed resolution or profile within one sequence");
                }
                if (!report.width)
                    report.width = int(width);
                if (report.width != int(width))
                    report.width = -1;
                report.bytes += int64_t(f.size);
            } catch (const Damaged &e) {
                problem(name + " — " + e.what(), true);
            } catch (const std::exception &e) {
                problem(name + " — " + e.what());
            }
            previous = name;
            tick("Checking frames", int(i + 1), int(files.size()), name);
        }
        report.writable = limit.empty();
        valid = issues.empty() && !files.empty();
    }
    void inventory(const File &root) {
        validateRoot(root);
        matchNames(names(root, false));
        int i = 0;
        for (auto &f : roll.frames) {
            tick("Checking for changes", ++i, int(roll.frames.size()), f.name);
            auto st = entry(root.fd, f.name);
            require(regular(st) && st.st_nlink == 1, "Linked file: " + f.name);
            same(f, st);
        }
    }
    void verifyRecord(const File &root, Journal &journal) {
        auto saved = journal.load(root, true);
        require(signature == journal.signature() && saved.frames.size() == roll.frames.size(),
                "Recovery changed since checking");
        for (size_t i = 0; i < saved.frames.size(); ++i)
            saved.frames[i].revision = roll.frames[i].revision;
        require(saved.encode() == roll.encode(), "Mismatched recovery record");
    }
    void hashes(Frame &f, Bytes &bytes, bool creating, bool interrupted) {
        auto h = f.legacyHeader(Bytes(bytes.begin(), bytes.begin() + 4096), interrupted);
        require(digest(h) == f.header, "Header changed");
        f.patch(bytes, true);
        auto original = digest(bytes);
        auto raw = digest(bytes.data() + f.profile.strip, bytes.size() - f.profile.strip);
        f.patch(bytes, false);
        auto output = digest(bytes);
        if (creating) {
            require(!checkContents || original == f.original, "Frame changed since checking");
            f.original = original;
            f.output = output;
            f.raw = raw;
        } else
            require(original == f.original && output == f.output && raw == f.raw,
                    "Frame differs from recovery hashes");
    }
    template <class Func> void each(const char *stage, Func action, int priority = -1) {
        int count = int(roll.frames.size());
        tick(stage, 0, count);
        for (int step = 0; step < count; ++step) {
            int i = priority < 0 ? step : step == 0 ? priority : step <= priority ? step - 1 : step;
            auto &frame = roll.frames[i];
            if (cancel)
                throw std::runtime_error("Cancelled");
            try {
                action(frame, i);
            } catch (const std::exception &e) {
                throw std::runtime_error(frame.name + " — " + e.what());
            }
            tick(stage, step + 1, count, frame.name);
        }
    }
    // Same-size writes can leave exFAT timestamps unchanged. Reopen every
    // endpoint after the entire batch, including skipped and resumed frames.
    void verifyExfat(const File &root, bool original) {
        if (!exfat(root.fd))
            return;
        each("Verifying final contents", [&](const Frame &f, int) {
            File input(root.fd, f.name, readOnly);
            input.lock(false);
            same(f, input.status());
            require(digest(input.read(size_t(f.size))) == (original ? f.original : f.output),
                    "Frame contents changed during verification. Preserve the files and recovery data.");
            same(f, input.status());
        });
    }
    void change(const File &root, bool restore) {
        require(report.writable && report.targets > 0, "In-place changes are unavailable");
        require(!restore || report.recovery, "No recovery record. Use a backup of this scan.");
        require(!(restore && report.recovery == 2) && !(!restore && report.recovery == 1),
                "Already complete");
        originalStorage(root.fd);
        require(volume(root.fd, true) == roll.volume, "Wrong disk");
        require(space(root.fd) >= reserve + int64_t(roll.frames.size()) * 1024,
                "Insufficient recovery space");
        Journal journal;
        if (report.recovery)
            verifyRecord(root, journal);
        else
            require(!exists(root.fd, recovery), "Recovery now exists. Check the folder again.");
        each(report.recovery ? "Verifying recovery" : "Preparing recovery", [&](Frame &f, int i) {
            File input(root.fd, f.name, f.profile.ready ? readOnly : readWrite);
            input.lock(!f.profile.ready);
            same(f, input.status());
            auto data = input.read(size_t(f.size));
            hashes(f, data, !report.recovery, journal.active == i);
            same(f, input.status());
        });
        if (!report.recovery)
            journal.create(root, roll.encode());
        inventory(root);
        each(
            restore ? "Restoring and verifying" : "Correcting and verifying",
            [&](Frame &f, int i) {
                if (f.profile.ready)
                    return;
                File input(root.fd, f.name, readWrite);
                input.lock();
                same(f, input.status());
                auto data = input.read(size_t(f.size));
                auto actual = digest(data);
                auto goal = restore ? f.original : f.output;
                if (actual == goal) {
                    if (i == journal.active)
                        input.sync(true);
                    return;
                }
                if (actual != (restore ? f.output : f.original)) {
                    require(i == journal.active, "File changed during operation");
                    hashes(f, data, false, true);
                }
                f.patch(data, restore);
                require(digest(data) == goal, "Cannot reconstruct target");
                journal.move(root, restore ? 'R' : 'C', i);
                boundary("intent");
                same(f, input.status());
                for (size_t j = 0; j < 3; ++j) {
                    input.write(restore ? f.saved[j] : technical()[j], f.profile.pos[j]);
                    boundary(j == 0 ? "matrix" : j == 1 ? "neutral" : "profile");
                }
                input.sync(true);
                f.revision = revision(afterWrite(input, root.fd, f.name));
                boundary("flushed");
                auto checkBytes = input.read(size_t(f.size));
                require(data == checkBytes && digest(checkBytes) == goal &&
                            digest(checkBytes.data() + f.profile.strip, size_t(f.size) - f.profile.strip) ==
                                f.raw,
                        "Read-back failed. Preserve the recovery folder.");
                same(f, input.status());
                boundary("verified");
            },
            journal.active);
        verifyExfat(root, restore);
        inventory(root);
        journal.move(root, restore ? 'r' : 'c', -1);
        report.recoveryBytes = journal.allocatedBytes();
        boundary("complete");
    }
    // A copy manifest pins the checked source inventory. On resume every existing
    // file is compared byte for byte with a newly reconstructed derivative.
    void copy(const File &root, const string &dest, bool run) {
        require(!report.pending && report.eligible, "Check the original scan first");
        File out = directory(dest);
        out.lock(run);
        auto destinationAncestors = guardTree(out);
        const auto target = absolute(out.fd);
        auto sourcePath = comparisonPath(selected) + "/", outputPath = comparisonPath(target) + "/";
        require(outputPath.find(sourcePath) != 0 && sourcePath.find(outputPath) != 0,
                "Choose a separate folder outside the source");
        report.available = space(out.fd);
#ifdef FK_TEST
        if (std::getenv("FK_NOSPACE"))
            report.available = 0;
#endif
        auto unit = copyUnit(out.fd);
        auto required = [unit](const Frame &f) { return (int64_t(f.size) + unit - 1) / unit * unit + 8192; };
        report.needed = reserve;
        for (auto &frame : roll.frames)
            report.needed += required(frame);
        const string finished = report.recursive ? "Scans" : "frames";
        const bool pending = exists(out.fd, pendingCopy);
        const string recordName = pending ? pendingCopy : copyRecord;
        bool resume = exists(out.fd, recordName), done = exists(out.fd, finished);
        list(out.fd, [&](const string &name) {
            require((resume && (name == recordName || name == finished || name == staging)) ||
                        (name.size() == 54 && name.rfind(".Filmkorn-", 0) == 0 && ends(name, ".partial")),
                    "Choose an empty folder or the same copy destination");
        });
        roll.destination = target + "|" + volume(out.fd, false);
        auto targetID = roll.destination;
        Bytes manifest = roll.encode();
        roll.destination.clear();
        require(!run || checkedDestination.empty() || checkedDestination == targetID,
                "The destination folder or drive was replaced. Check the destination again.");
        File media;
        std::set<string> existing;
        if (resume) {
            File saved(out.fd, recordName, readOnly);
            require(saved.status().st_size == int64_t(manifest.size()) &&
                        saved.read(manifest.size()) == manifest,
                    "Destination record or source has changed. Choose a new empty folder.");
            bool partial = exists(out.fd, staging);
            require(!done || !partial, "Ambiguous output directories");
            if (done || partial) {
                media = directory(done ? finished : staging, out.fd);
                require(info(media.fd).st_dev == info(out.fd).st_dev, "Output folder is on another disk");
                auto listOut = names(media, false, true);
                existing.insert(listOut.begin(), listOut.end());
                size_t matches = 0;
                for (auto &f : roll.frames)
                    if (existing.count(f.name)) {
                        report.needed -= required(f);
                        ++matches;
                    }
                require(matches == existing.size() && (!done || matches == roll.frames.size()),
                        "Unexpected or missing output frames");
            }
        }
        if (!run) {
            checkedDestination = targetID;
            return;
        }
        require(report.available >= report.needed, "Insufficient space for this copy");
        if (!resume) {
            string temp = ".Filmkorn-" + uid() + ".partial";
            File record(out.fd, temp, createFlags);
            record.write(manifest);
            boundary("copyStage");
            record.sync();
            require(record.read(manifest.size()) == manifest, "Copy record failed verification");
            publish(out.fd, temp, out.fd, copyRecord);
            out.sync();
            boundary("copyRecord");
        }
        if (!opened(media))
            media = make(out.fd, staging);
        struct Verified {
            string version;
            Digest expected;
        };
        std::map<string, Verified> versions;
        const bool verifyContents = exfat(out.fd);
        string folder;
        each("Copying and verifying", [&](Frame &f, int) {
            File input(root.fd, f.name, readOnly);
            input.lock(false);
            same(f, input.status());
            auto data = input.read(size_t(f.size));
            same(f, input.status());
            require(digest(data.data(), 4096) == f.header, "Header changed");
            if (report.recovery || checkContents)
                require(digest(data) == f.original, "Frame changed since checking");
            auto raw = digest(data.data() + f.profile.strip, size_t(f.size) - f.profile.strip);
            f.patch(data, false);
            auto expected = digest(data);
            if (!existing.count(f.name)) {
                if (parent(f.name) != folder) {
                    folder = parent(f.name);
                    for (size_t pos = 0; (pos = f.name.find('/', pos)) != string::npos; ++pos) {
                        auto path = f.name.substr(0, pos);
                        if (!exists(media.fd, path))
                            make(media.fd, path);
                        auto dir = directory(path, media.fd);
                        require(info(dir.fd).st_dev == info(out.fd).st_dev, "Output volume changed");
                    }
                }
                string tmp = ".Filmkorn-" + uid() + ".partial";
                File scratch(out.fd, tmp, createFlags);
                scratch.write(data);
                scratch.sync();
                boundary("copyWrite");
                require(scratch.status().st_size == int64_t(f.size), "Copy size differs");
                // Read back before publication to make an interrupted file
                // distinguishable from a verified derivative on the next run.
                require(scratch.read(size_t(f.size)) == data, "Copy failed verification");
                publish(out.fd, tmp, media.fd, f.name);
                boundary("copyPublish");
            }
            File result(media.fd, f.name, readOnly);
            auto st = result.status();
            require(st.st_size == int64_t(f.size), "Output size differs");
            auto bytes = result.read(size_t(f.size));
            require(data == bytes && digest(bytes) == expected &&
                        digest(bytes.data() + f.profile.strip, size_t(f.size) - f.profile.strip) == raw &&
                        inspect(Bytes(bytes.begin(), bytes.begin() + 4096), f.size).ready,
                    "Existing copy differs. Keep it separate and choose a new empty destination.");
            versions.emplace(f.name, Verified{identity(st) + "/" + revision(st), expected});
        });
        verifyExfat(root, true);
        inventory(root);
        matchNames(names(media, false, true));
        each("Verifying output folder", [&](Frame &f, int) {
            File file(media.fd, f.name, readOnly);
            auto st = file.status();
            const auto &verified = versions.at(f.name);
            require(verified.version == identity(st) + "/" + revision(st),
                    "Output changed during verification");
            if (verifyContents) {
                file.lock(false);
                require(st.st_size == int64_t(f.size) &&
                            digest(file.read(size_t(f.size))) == verified.expected,
                        "Copy contents changed during verification. Choose a new empty destination.");
            }
        });
        require(absolute(out.fd) == target &&
                    absolute(media.fd) == target + "/" + (done ? finished : staging),
                "Destination moved during copy");
        media.sync();
        if (!done) {
            auto mediaId = info(media.fd).st_ino;
            beforeFolderMove(media);
            // The folder can acquire its final name before we know the move
            // succeeded intact. Keep the existing record visibly incomplete
            // across a crash or a failed attempt to move the folder back.
            if (!pending) {
                publish(out.fd, copyRecord, out.fd, pendingCopy);
                out.sync();
            }
            publish(out.fd, staging, out.fd, finished);
            try {
                boundary("copyRenamed");
                auto published = directory(finished, out.fd);
                if (verifyContents) {
                    matchNames(names(published, false, true));
                    for (auto &f : roll.frames) {
                        auto st = entry(published.fd, f.name);
                        require(versions.at(f.name).version == identity(st) + "/" + revision(st),
                                "The copy changed during verification. Choose a new empty destination.");
                    }
                } else
                    require(info(published.fd).st_ino == mediaId, "Published folder changed");
                out.sync();
            } catch (...) {
                // Never overwrite another folder. If the move is blocked,
                // the pending record still protects all nested sequences.
                publish(out.fd, finished, out.fd, staging);
                throw;
            }
        }
        if (!done || pending)
            publish(out.fd, pendingCopy, out.fd, copyRecord);
        out.sync();
    }
    void execute(int action, bool recursive, const string &src, const string &dst) {
        if (action == FK_CHECK) {
            scan(src, recursive);
            return;
        }
        require(valid, "Check the folder again before continuing");
        auto root = directory(src);
        auto ancestors = guardTree(root);
        root.lock(action == FK_CORRECT || action == FK_RESTORE);
        validateRoot(root);
        if (action != FK_DESTINATION) {
            valid = false;
            inventory(root);
        }
        if (action == FK_COPY || action == FK_DESTINATION)
            copy(root, dst, action == FK_COPY);
        else if (action == FK_CORRECT || action == FK_RESTORE)
            change(root, action == FK_RESTORE);
        else
            throw std::runtime_error("Unknown operation");
    }
};
} // namespace dng::files
using dng::files::Job;
extern "C" {
void *fk_create() {
    return new Job;
}
void fk_free(void *p) {
    delete static_cast<Job *>(p);
}
void fk_cancel(void *p) {
    static_cast<Job *>(p)->cancel = true;
}
void fk_reset(void *p) {
    static_cast<Job *>(p)->cancel = false;
}
FKResult fk_run(void *p, int op, int recursive, const char *src, const char *dst, FKProgress cb,
                void *context) {
    auto &job = *static_cast<Job *>(p);
    job.error.clear();
    job.callback = cb;
    job.user = context;
    job.last = {};
    try {
        job.execute(op, recursive, src, dst);
    } catch (const std::exception &e) {
        job.error = e.what();
    }
    auto r = job.report;
    r.error = job.error.c_str();
    r.issues = job.issues.c_str();
    r.limit = job.limit.c_str();
    return r;
}
}
