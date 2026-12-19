#include "api.h"
#include <cstdlib>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <string>
#ifdef _WIN32
#include "windows/files.hpp"
#else
#include <sys/resource.h>
#include <unistd.h>
#endif
using std::string;
static void progress(void *job, const char *stage, int n, int, const char *) {
    // Let the regression suite run a second process at a known phase.
    const char *pauseAt = std::getenv("FK_PAUSE");
    if (pauseAt && n == 0 && string(stage) == pauseAt) {
        std::cout << "paused" << std::endl;
        if (std::cin.get() != 'x')
            std::exit(2);
    }
    const char *stop = std::getenv("FK_CANCEL");
    if (stop && string(stage) == stop && n > 0)
        fk_cancel(job);
}
#ifdef _WIN32
int wmain(int argc, wchar_t **args) {
    std::vector<string> argv;
    for (int i = 0; i < argc; ++i)
        argv.push_back(dng::utf8(args[i]));
    if (argc == 3 && (argv[1] == "hold" || argv[1] == "read")) {
        auto folder = dng::files::directory(argv[2]);
        folder.lock(argv[1] == "hold");
        std::cout << "locked" << std::endl;
        std::cin.get();
        return 0;
    }
#else
int main(int argc, char **argv) {
#endif
    if (argc < 3)
        return 2;
    std::map<string, int> actions{{"check", FK_CHECK},
                                  {"copy", FK_COPY},
                                  {"dest", FK_DESTINATION},
                                  {"correct", FK_CORRECT},
                                  {"restore", FK_RESTORE}};
    void *job = fk_create();
    string path = argv[2], destination = argc > 3 ? argv[3] : "";
    auto run = [&](int op) {
        auto r = fk_run(job, op, std::getenv("FK_TREE") != nullptr, path.c_str(), destination.c_str(),
                        progress, job);
        std::cout << "eligible=" << r.eligible << " ready=" << r.ready << " bad=" << r.damaged
                  << " unsupported=" << r.unsupported << " folders=" << r.folders << " pending=" << r.pending
                  << " writable=" << r.writable << " " << r.limit << "\n";
        if (*r.issues || *r.error)
            std::cerr << r.issues << r.error << "\n";
        return !*r.issues && !*r.error;
    };
    bool ok = run(FK_CHECK);
    if (ok && std::getenv("FK_SWAP")) {
        if (!run(FK_DESTINATION))
            return 3;
        std::filesystem::rename(argv[3], string(argv[3]) + ".old");
        std::filesystem::create_directory(argv[3]);
    }
    if (ok && std::getenv("FK_MUTATE")) {
        std::ofstream file(path + "/00000001.dng", std::ios::binary | std::ios::in | std::ios::out);
        file.seekp(-1, std::ios::end);
        file.put(1);
    }
    if (ok && actions.at(argv[1]) != FK_CHECK)
        ok = run(actions.at(argv[1]));
    fk_free(job);
#ifndef _WIN32
    struct rusage ru{};
    getrusage(RUSAGE_SELF, &ru);
    std::cout << "Peak RSS " << ru.ru_maxrss << " bytes\n";
#endif
    return ok ? 0 : 1;
}
