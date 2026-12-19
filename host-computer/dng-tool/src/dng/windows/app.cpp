#include "../api.h"
#include "text.hpp"
#include <commctrl.h>
#include <shobjidl.h>
#include <shellapi.h>
#include <filesystem>
#include <mutex>
#include <thread>
#include <vector>

#pragma comment(                                                                                             \
    linker,                                                                                                  \
    "\"/manifestdependency:type='win32' name='Microsoft.Windows.Common-Controls' version='6.0.0.0' processorArchitecture='*' publicKeyToken='6595b64144ccf1df' language='*'\"")

namespace {
using namespace dng;
using std::to_wstring;
using std::wstring;
using std::filesystem::path;
constexpr wchar_t title[] = L"Filmkorn DNG Tool";
constexpr wchar_t guidance[] = L"Scans made with Filmkorn Scanner firmware 1.1 or later are ready to use. "
                               L"Scans made with 1.0.0 or earlier need tag correction. What matters is the "
                               L"firmware used when you scanned the film.";
constexpr UINT finished = WM_APP + 1;
enum Control {
    Choose = 100,
    Tree,
    Originals,
    Copy,
    Destination,
    Convert,
    FixCopy,
    Restore,
    ShowIssues,
    Help,
    Again,
    Reset,
    OpenRecovery,
    Quit,
    ResumeRestore,
    Stage,
    Count,
    Filename,
    Bar,
    Import,
    Back
};
wstring number(int n) {
    auto s = to_wstring(n);
    for (int i = int(s.size()) - 3; i > 0; i -= 3)
        s.insert(i, L",");
    return s;
}
wstring frames(int n) {
    return number(n) + (n == 1 ? L" frame" : L" frames");
}
wstring sizeText(int64_t bytes) {
    wchar_t result[64];
    double v = double(bytes);
    int i = 0;
    while (v >= 1000 && i < 4) {
        v /= 1000;
        ++i;
    }
    const wchar_t *units[] = {L"bytes", L"KB", L"MB", L"GB", L"TB"};
    swprintf_s(result, L"%.1f %s", v, units[i]);
    return result;
}
struct Report : FKResult {
    wstring message, problems, reason;
    explicit Report(FKResult r = {})
        : FKResult(r), message(wide(r.error ? r.error : "")), problems(wide(r.issues ? r.issues : "")),
          reason(wide(r.limit ? r.limit : "")) {
        error = issues = limit = nullptr;
    }
    wstring summary() const {
        wstring resolution = width == 4056 ? L"4K" : width == 2028 ? L"2K" : width < 0 ? L"2K + 4K" : L"DNG";
        return resolution + L"   ·   " + frames(total) +
               (recursive ? L"   ·   " + number(folders) + (folders == 1 ? L" folder" : L" folders") : L"");
    }
};
struct Progress {
    wstring stage, file;
    int count = 0, total = 0;
};
struct Window {
    HWND hwnd{};
    HFONT normal{}, bold{}, heading{};
    int dpi = 96;
    void *job = fk_create();
    std::thread worker;
    std::mutex mutex;
    Progress progress;
    Report result, response;
    path source, destination;
    wstring failure, destinationError;
    bool recursive = false, originals = true, restoring = false, child = false, stopping = false;
    bool showingIssues = false, closing = false, modal = false;
    int operation = -1, done = -1, failed = -1;
    ~Window() {
        fk_free(job);
        for (auto f : {normal, bold, heading})
            DeleteObject(f);
    }
    path recovery() const { return source / L"Filmkorn Recovery"; }
    path output() const { return destination / (result.recursive ? L"Scans" : L"frames"); }
    static void update(void *context, const char *stage, int n, int total, const char *file) {
        auto &app = *static_cast<Window *>(context);
        std::lock_guard<std::mutex> lock(app.mutex);
        app.progress = {wide(stage), wide(file), n, total};
    }
    void run(int op) {
        if (operation >= 0)
            return;
        operation = op;
        done = failed = -1;
        failure.clear();
        destinationError.clear();
        stopping = child = showingIssues = false;
        progress = {op == FK_DESTINATION ? L"Checking destination" : L"Checking folder", L""};
        fk_reset(job);
        draw();
        worker = std::thread([this, op] {
            SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED);
            try {
                auto check = [&](const path &folder) {
                    return fk_run(job, op, recursive, utf8(folder.native()).c_str(),
                                  utf8(destination.native()).c_str(), update, this);
                };
                auto r = check(source);
                child = op == FK_CHECK && !restoring && r.noFrames && r.useFramesChild;
                if (child)
                    r = check(source / L"frames");
                response = Report(r);
            } catch (const std::exception &e) {
                response = Report();
                response.message = wide(e.what());
            }
            SetThreadExecutionState(ES_CONTINUOUS);
            PostMessageW(hwnd, finished, 0, 0);
        });
    }
    void received() {
        worker.join();
        KillTimer(hwnd, 1);
        int op = operation;
        operation = -1;
        if (closing) {
            DestroyWindow(hwnd);
            return;
        }
        if (child)
            source /= L"frames";
        if (op == FK_DESTINATION && !response.message.empty()) {
            destinationError = response.message;
            destination.clear();
        } else {
            result = std::move(response);
            failure = result.message;
            if (failure.empty()) {
                recursive = result.recursive != 0;
                if (op == FK_CHECK) {
                    originals = originals && result.writable && destination.empty();
                    if (result.problems.empty() && restoring) {
                        restoring = false;
                        if (!result.recovery)
                            failure = L"This folder has no recovery record. Choose the original Filmkorn "
                                      L"Recovery folder.";
                        else if (result.recovery == 2)
                            failure = L"The original tags have already been restored.";
                        else if (!result.writable)
                            failure = result.reason;
                        else {
                            draw();
                            confirm(true);
                            return;
                        }
                    } else if (result.problems.empty() && !destination.empty() && result.eligible &&
                               !result.pending) {
                        run(FK_DESTINATION);
                        return;
                    }
                } else if (op != FK_DESTINATION)
                    done = op;
            }
            if (!failure.empty())
                failed = op;
        }
        restoring = false;
        draw();
    }
    void select(path p, bool restore = false, bool keep = false, bool preserveMode = false) {
        if (operation >= 0 || p.empty() || modal)
            return;
        if (p.filename() == L"Filmkorn Recovery") {
            p = p.parent_path();
            restore = true;
        }
        source = p;
        restoring = restore;
        if (!keep)
            destination.clear();
        if (!keep && !preserveMode)
            originals = true;
        run(FK_CHECK);
    }
    void choose(int id) {
        IFileOpenDialog *dialog = nullptr;
        if (FAILED(CoCreateInstance(CLSID_FileOpenDialog, nullptr, CLSCTX_INPROC_SERVER,
                                    IID_PPV_ARGS(&dialog)))) {
            MessageBoxW(hwnd, L"Cannot open the folder picker. Drop a folder here instead.", title,
                        MB_ICONERROR);
            return;
        }
        bool target = id == Destination;
        dialog->SetOptions(FOS_PICKFOLDERS | FOS_FORCEFILESYSTEM | FOS_PATHMUSTEXIST | FOS_NOCHANGEDIR |
                           FOS_DONTADDTORECENT | FOS_NODEREFERENCELINKS);
        dialog->SetTitle(target
                             ? L"Choose an empty folder outside the scan, or the same destination to resume"
                         : id == Restore ? L"Choose Filmkorn Recovery or its original folder"
                         : recursive     ? L"Choose a collection of scans"
                                         : L"Choose a roll or its frames folder");
        dialog->SetOkButtonLabel(target ? L"Use Destination" : L"Check Folder");
        if (target) {
            IShellItem *base = nullptr;
            if (SUCCEEDED(SHCreateItemFromParsingName(source.parent_path().c_str(), nullptr,
                                                      IID_PPV_ARGS(&base)))) {
                dialog->SetFolder(base);
                base->Release();
            }
        }
        modal = true;
        path chosen;
        IShellItem *item = nullptr;
        if (SUCCEEDED(dialog->Show(hwnd)) && SUCCEEDED(dialog->GetResult(&item))) {
            PWSTR name = nullptr;
            if (SUCCEEDED(item->GetDisplayName(SIGDN_FILESYSPATH, &name))) {
                chosen = name;
                CoTaskMemFree(name);
            }
            item->Release();
        }
        dialog->Release();
        modal = false;
        if (!chosen.empty()) {
            if (target) {
                destination = chosen;
                run(FK_DESTINATION);
            } else
                select(chosen, id == Restore);
        }
    }
    void confirm(bool restore) {
        if (!result.writable || !result.problems.empty() || !failure.empty() || operation >= 0)
            return;
        int n = restore ? result.restoreCount : result.eligible;
        wstring prompt =
            !n        ? L"Finish verification?"
            : restore ? L"Restore original tags for " + frames(n) + L"?"
                      : L"Convert " + number(n) + (n == 1 ? L" original frame?" : L" original frames?");
        wstring body = source.native() +
                       L"\n\nThis changes how Resolve reads these files. Your grades stay the same. "
                       L"Keep a separate backup of your pictures.";
        TASKDIALOG_BUTTON buttons[] = {{IDCANCEL, L"Cancel"}, {IDOK, restore ? L"Restore" : L"Convert"}};
        TASKDIALOGCONFIG c{};
        c.cbSize = sizeof(c);
        c.hwndParent = hwnd;
        c.dwFlags = TDF_ALLOW_DIALOG_CANCELLATION | TDF_POSITION_RELATIVE_TO_WINDOW;
        c.pszWindowTitle = title;
        c.pszMainInstruction = prompt.c_str();
        c.pszContent = body.c_str();
        c.pButtons = buttons;
        c.cButtons = 2;
        c.nDefaultButton = IDCANCEL;
        int action = 0;
        modal = true;
        auto hr = TaskDialogIndirect(&c, &action, nullptr, nullptr);
        modal = false;
        if (SUCCEEDED(hr) && action == IDOK)
            run(restore ? FK_RESTORE : FK_CORRECT);
        else if (FAILED(hr))
            MessageBoxW(hwnd, L"Cannot show confirmation. No changes were made.", title, MB_ICONERROR);
    }
    void stop() {
        stopping = true;
        fk_cancel(job);
        EnableWindow(GetDlgItem(hwnd, IDCANCEL), FALSE);
    }
    void command(int id) {
        if (modal)
            return;
        if (operation >= 0) {
            if (id == IDCANCEL)
                stop();
            return;
        }
        if (id == Choose || id == Restore || id == Destination) {
            choose(id);
            return;
        }
        switch (id) {
        case Reset:
            source.clear();
            destination.clear();
            failure.clear();
            destinationError.clear();
            recursive = showingIssues = false;
            originals = true;
            done = failed = -1;
            break;
        case Tree:
            recursive = !recursive;
            if (!source.empty()) {
                select(source, false, false, true);
                return;
            }
            break;
        case ShowIssues:
            showingIssues = true;
            break;
        case Back:
        case IDCANCEL:
            showingIssues = false;
            break;
        case Originals:
        case Copy:
            originals = id == Originals;
            break;
        case Again:
            select(source, false, failed != FK_COPY || failure == L"Cancelled", true);
            return;
        case Convert:
        case ResumeRestore:
            confirm(id == ResumeRestore);
            return;
        case FixCopy:
            run(FK_COPY);
            return;
        case Quit:
            DestroyWindow(hwnd);
            return;
        case OpenRecovery:
        case Import:
            ShellExecuteW(hwnd, L"open", (id == OpenRecovery ? recovery() : output()).c_str(), nullptr,
                          nullptr, SW_SHOW);
            return;
        case Help:
            MessageBoxW(hwnd,
                        (wstring(guidance) +
                         L"\n\nDrop a roll or its frames folder. Use Include subfolders for a collection. "
                         L"Each folder should contain one numbered sequence.\n\nTo resume a copy, choose the "
                         L"same folders. For unfinished changes, "
                         L"check the original folder and choose to finish or restore.\n\nChoose Restore "
                         L"Original Tags and select Filmkorn Recovery to undo. "
                         L"Keep a separate backup of your pictures.")
                            .c_str(),
                        L"Preparing Filmkorn scans", MB_OK | MB_ICONINFORMATION);
            return;
        default:
            return;
        }
        draw();
        if (id == Tree || id == Originals || id == Copy)
            SetFocus(GetDlgItem(hwnd, id));
    }
    int px(int v) const { return MulDiv(v, dpi, 96); }
    HFONT font(int size, int weight) const {
        return CreateFontW(-px(size), 0, 0, 0, weight, FALSE, FALSE, FALSE, DEFAULT_CHARSET,
                           OUT_DEFAULT_PRECIS, CLIP_DEFAULT_PRECIS, CLEARTYPE_QUALITY, DEFAULT_PITCH,
                           L"Segoe UI");
    }
    HWND add(const wchar_t *cls, const wstring &text, int id, int x, int y, int width, int height,
             DWORD style, HFONT face = nullptr) const {
        HWND h = CreateWindowExW(0, cls, text.c_str(), WS_CHILD | WS_VISIBLE | style, px(x), px(y), px(width),
                                 px(height), hwnd, reinterpret_cast<HMENU>(INT_PTR(id)),
                                 GetModuleHandleW(nullptr), nullptr);
        SendMessageW(h, WM_SETFONT, reinterpret_cast<WPARAM>(face ? face : normal), FALSE);
        return h;
    }
    HWND label(const wstring &text, int y, int height = 22, HFONT face = nullptr, int x = 26, int width = 596,
               int id = 0, DWORD flags = SS_LEFT) const {
        return add(L"STATIC", text, id, x, y, width, height, SS_NOPREFIX | flags, face);
    }
    void location(const path &p, int y) const {
        label(p.native(), y, 23, nullptr, 26, 596, 0, SS_PATHELLIPSIS);
    }
    void button(int id, const wchar_t *text, int x, int y, int width, bool primary = false,
                bool enabled = true) const {
        auto h = add(L"BUTTON", text, id, x, y, width, 34,
                     WS_TABSTOP | (primary ? BS_DEFPUSHBUTTON : BS_PUSHBUTTON));
        EnableWindow(h, enabled);
    }
    void option(int id, const wchar_t *text, int y, bool selected, bool enabled = true) const {
        auto h = add(L"BUTTON", text, id, 26, y, 196, 25,
                     WS_TABSTOP | (id == Tree ? BS_CHECKBOX : BS_RADIOBUTTON), id == Tree ? normal : bold);
        SendMessageW(h, BM_SETCHECK, selected ? BST_CHECKED : BST_UNCHECKED, 0);
        EnableWindow(h, enabled);
    }
    void rule(int y) const { add(L"STATIC", L"", 0, 26, y, 596, 2, SS_ETCHEDHORZ); }
    void actions(int y) const {
        button(Restore, L"Restore Original Tags…", 26, y, 174);
        button(Help, L"Help", 210, y, 66);
    }
    void tick() {
        std::lock_guard<std::mutex> lock(mutex);
        auto &p = progress;
        SetDlgItemTextW(hwnd, Stage, stopping ? L"Stopping safely…" : p.stage.c_str());
        SetDlgItemTextW(hwnd, Filename, p.file.c_str());
        SetDlgItemTextW(
            hwnd, Count,
            (p.total > 0 ? number(p.count) + L" of " + frames(p.total) : frames(p.count) + L" found")
                .c_str());
        auto bar = GetDlgItem(hwnd, Bar);
        auto style = GetWindowLongW(bar, GWL_STYLE);
        if (bool(style & PBS_MARQUEE) != (p.total <= 0)) {
            SetWindowLongW(bar, GWL_STYLE, style ^ PBS_MARQUEE);
            SendMessageW(bar, PBM_SETMARQUEE, p.total <= 0, 35);
        }
        if (p.total > 0) {
            SendMessageW(bar, PBM_SETRANGE32, 0, p.total);
            SendMessageW(bar, PBM_SETPOS, p.count, 0);
        }
    }
    void draw() {
        SendMessageW(hwnd, WM_SETREDRAW, FALSE, 0);
        while (auto h = GetWindow(hwnd, GW_CHILD))
            DestroyWindow(h);
        int height = 0, width = 648, focus = Choose;
        const auto &r = result;
        if (operation >= 0) {
            label(L"", 22, 36, heading, 26, 596, Stage);
            add(PROGRESS_CLASSW, L"", Bar, 26, 70, 596, 10, PBS_SMOOTH);
            label(L"", 96, 24, bold, 26, 210, Count);
            label(L"", 96, 24, nullptr, 242, 380, Filename, SS_PATHELLIPSIS | SS_RIGHT);
            rule(137);
            label(operation == FK_COPY ? L"Resume later with the same source and destination."
                                       : L"Keep the drive connected until the operation stops.",
                  163, 26, nullptr, 26, 476);
            button(IDCANCEL, L"Cancel", 518, 156, 104);
            focus = IDCANCEL;
            height = 212;
            tick();
            SetTimer(hwnd, 1, 80, nullptr);
        } else if (source.empty()) {
            auto image = add(L"STATIC", L"", 0, 25, 22, 56, 56, SS_ICON);
            SendMessageW(image, STM_SETICON,
                         reinterpret_cast<WPARAM>(LoadImageW(GetModuleHandleW(nullptr), MAKEINTRESOURCE(1),
                                                             IMAGE_ICON, px(52), px(52), LR_SHARED)),
                         0);
            label(L"Prepare older Filmkorn scans", 23, 32, heading, 94, 528);
            label(L"Correct color tags without changing the RAW picture data.", 58, 24, nullptr, 94, 528);
            rule(99);
            label(L"Older scans can show flicker or color changes that aren’t on the film. "
                  L"Check a folder to see whether its tags need correction. No re-scanning is necessary.",
                  118, 48);
            label(guidance, 176, 68);
            rule(257);
            label(L"Drop a scan folder here", 278, 24, bold, 26, 396);
            label(L"Every frame is checked before any changes.", 306, 24, nullptr, 26, 414);
            button(Choose, L"Choose Folder…", 462, 284, 160, true);
            option(Tree, L"Include subfolders", 343, recursive);
            rule(386);
            actions(405);
            height = 461;
        } else if (!failure.empty()) {
            label(failure == L"Cancelled" ? L"Cancelled"
                  : r.noFrames            ? L"No DNGs in this folder"
                                          : L"Couldn’t finish",
                  20, 36, heading);
            add(L"EDIT", failure, 0, 26, 68, 596, 86, ES_MULTILINE | ES_READONLY | WS_VSCROLL | WS_TABSTOP);
            location(source, 166);
            if (!destination.empty())
                location(destination, 193);
            if (failed == FK_COPY)
                label(failure == L"Cancelled" ? L"To resume, choose the same source and destination."
                                               : L"Do not import this copy.", 225);
            else if (failed == FK_CORRECT || failed == FK_RESTORE)
                label(L"Keep the recovery folder and check this scan again to continue.", 225);
            option(Tree, L"Include subfolders", 263, recursive);
            rule(304);
            button(Choose, L"Choose Folder…", 26, 322, 151);
            button(Reset, L"Start Over", 371, 322, 109);
            button(Again, L"Check Again", 490, 322, 132, true);
            focus = Again;
            height = 380;
        } else if (showingIssues) {
            label(L"Files to review", 22, 36, heading);
            wstring text;
            for (auto c : r.problems) {
                if (c == L'\n')
                    text += L'\r';
                text += c;
            }
            add(L"EDIT", text, 0, 26, 74, 596, 298,
                ES_MULTILINE | ES_READONLY | WS_VSCROLL | WS_TABSTOP | WS_BORDER);
            button(Back, L"Done", 522, 390, 100, true);
            focus = Back;
            height = 448;
        } else if (done >= 0 || (r.problems.empty() && !r.eligible && !r.pending)) {
            width = 472;
            label(done == FK_RESTORE ? L"Original tags restored"
                  : done >= 0        ? L"All done!"
                                     : L"Ready to use",
                  20, 37, heading, 26, 420);
            label(r.summary() + (done < 0 ? L"   ·   Files unchanged." : L""), 66, 24, nullptr, 26, 420);
            int y = 106;
            if (done == FK_COPY) {
                button(Import, L"Open copy in Explorer", 26, y, 198);
                y += 52;
            } else if (done >= 0 || r.recovery == 1) {
                button(OpenRecovery, L"Recovery folder", 26, y, 153);
                if (r.recoveryBytes >= 0)
                    label(sizeText(r.recoveryBytes) + L" on disk", y + 7, 22, nullptr, 195, 244);
                y += 52;
            } else if (r.subfolders && !recursive) {
                option(Tree, L"Include subfolders", y, recursive);
                y += 44;
            }
            button(Quit, L"Quit", 214, y, 89);
            button(Reset, L"Convert more", 313, y, 133, true);
            focus = Reset;
            height = y + 57;
        } else {
            bool issues = !r.problems.empty();
            label(issues      ? L"Check these files"
                  : r.pending ? L"Unfinished changes"
                              : L"Needs correction",
                  18, 34, heading, 26, 420);
            button(Choose, L"Choose Folder…", 475, 18, 147);
            location(source, 62);
            if (!r.recovery)
                option(Tree, L"Include subfolders", 98, recursive);
            label(r.summary() + (r.subfolders && !recursive ? L"   ·   Top folder only" : L""), 100, 25,
                  nullptr, 220, 402, 0, SS_RIGHT);
            rule(137);
            int counts[] = {r.eligible, r.ready, r.unsupported, r.damaged};
            const wchar_t *labels[] = {L"To correct", L"Already correct", L"Unsupported", L"Damaged"};
            for (int i = 0; i < 4; i++) {
                label(number(counts[i]), 151, 29, bold, 26 + i * 149, 149, 0, SS_CENTER);
                label(labels[i], 178, 25, nullptr, 26 + i * 149, 149, 0, SS_CENTER);
            }
            rule(212);
            if (issues) {
                label(L"Resolve the reported problems and check again. No files have been changed.", 234);
                label(r.problems.substr(0, r.problems.find(L'\n')), 269, 44, nullptr, 26, 596, 0,
                      SS_ENDELLIPSIS);
                actions(333);
                button(ShowIssues, L"Show Problems…", 315, 333, 158, true);
                button(Again, L"Check Again", 483, 333, 139);
                focus = ShowIssues;
                height = 390;
            } else if (r.pending) {
                label(L"Finish correcting this selection or restore its original tags.", 231, 25, bold);
                location(recovery(), 267);
                button(OpenRecovery, L"Recovery folder", 26, 302, 157);
                label(r.writable ? sizeText(r.recoveryBytes) + L" on disk" : r.reason, 306, 52, nullptr, 195,
                      426);
                rule(366);
                button(ResumeRestore, L"Restore Original Tags…", 26, 384, 182, false, r.writable);
                button(Convert, L"Resume Correction…", 437, 384, 185, false, r.writable);
                focus = OpenRecovery;
                height = 443;
            } else {
                option(Originals, L"Fix originals", 227, originals, r.writable);
                label(r.writable ? L"Saves the original tags for verified restoration." : r.reason, 256, 43,
                      nullptr, 47, 575, 0, SS_ENDELLIPSIS);
                if (originals) {
                    location(recovery(), 288);
                    if (r.recovery)
                        button(OpenRecovery, L"Recovery folder", 464, 222, 158);
                }
                option(Copy, L"Fix a copy", 321, !originals);
                label(L"Keeps the originals and the appearance of existing Resolve projects unchanged.", 351,
                      42, nullptr, 47, 575);
                int y = 401;
                if (!originals) {
                    if (!destination.empty())
                        location(output(), y);
                    auto space = destination.empty() ? L"About " + sizeText(r.bytes) + L" needed"
                                                     : sizeText(r.needed) + L" needed   ·   " +
                                                           sizeText(r.available) + L" available";
                    if (!destinationError.empty())
                        space = destinationError;
                    else if (!destination.empty() && r.needed > r.available)
                        space = L"Insufficient space. " + space;
                    label(space, y + 26, 44, nullptr, 26, 596, 0, SS_ENDELLIPSIS);
                    y += 75;
                    if (recursive) {
                        label(L"Keeps the folder structure and copies ready scans unchanged.", y);
                        y += 33;
                    }
                }
                label(L"Only metadata changes. The scanned pixels stay untouched.", y);
                rule(y + 35);
                actions(y + 53);
                if (originals) {
                    button(Convert, L"Fix Originals…", 469, y + 53, 153);
                    focus = Convert;
                } else if (destination.empty()) {
                    button(Destination, L"Choose Destination…", 433, y + 53, 189, true);
                    focus = Destination;
                } else {
                    button(Destination, L"Change Destination…", 305, y + 53, 179);
                    button(FixCopy, L"Fix Copy", 494, y + 53, 128, true, r.needed <= r.available);
                    focus = r.needed <= r.available ? FixCopy : Destination;
                }
                height = y + 109;
            }
        }
        RECT rct{0, 0, px(width), px(height)};
        AdjustWindowRectExForDpi(&rct, DWORD(GetWindowLongW(hwnd, GWL_STYLE)), FALSE, 0, dpi);
        int w = rct.right - rct.left, h = rct.bottom - rct.top;
        RECT old{};
        GetWindowRect(hwnd, &old);
        MONITORINFO monitor{};
        monitor.cbSize = sizeof(monitor);
        GetMonitorInfoW(MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST), &monitor);
        auto area = monitor.rcWork;
        int x = (old.left + old.right - w) / 2, y = (old.top + old.bottom - h) / 2;
        SetWindowPos(hwnd, nullptr, std::max<int>(area.left, std::min<int>(area.right - w, x)),
                     std::max<int>(area.top, std::min<int>(area.bottom - h, y)), w, h, SWP_NOZORDER);
        SendMessageW(hwnd, WM_SETREDRAW, TRUE, 0);
        RedrawWindow(hwnd, nullptr, nullptr, RDW_INVALIDATE | RDW_ERASE | RDW_ALLCHILDREN);
        SetFocus(GetDlgItem(hwnd, focus));
    }
    LRESULT message(UINT msg, WPARAM w, LPARAM l) {
        switch (msg) {
        case WM_CREATE: {
            // Keep the longest recursive-copy view within the desktop work area.
            RECT work{};
            SystemParametersInfoW(SPI_GETWORKAREA, 0, &work, 0);
            dpi = int(GetDpiForWindow(hwnd));
            if (work.bottom > work.top)
                dpi = std::min(dpi, MulDiv(work.bottom - work.top, 96, 676));
            normal = font(15, FW_NORMAL);
            bold = font(17, FW_SEMIBOLD);
            heading = font(23, FW_SEMIBOLD);
            DragAcceptFiles(hwnd, TRUE);
            return 0;
        }
        case WM_DROPFILES: {
            auto drop = reinterpret_cast<HDROP>(w);
            if (DragQueryFileW(drop, UINT_MAX, nullptr, 0) == 1) {
                std::vector<wchar_t> text(DragQueryFileW(drop, 0, nullptr, 0) + 1);
                DragQueryFileW(drop, 0, text.data(), UINT(text.size()));
                select(text.data());
            }
            DragFinish(drop);
            return 0;
        }
        case WM_COMMAND:
            if (HIWORD(w) == BN_CLICKED)
                command(LOWORD(w));
            return 0;
        case WM_CTLCOLORSTATIC:
            SetBkColor(reinterpret_cast<HDC>(w), GetSysColor(COLOR_WINDOW));
            SetTextColor(reinterpret_cast<HDC>(w), GetSysColor(COLOR_WINDOWTEXT));
            return reinterpret_cast<LRESULT>(GetSysColorBrush(COLOR_WINDOW));
        case WM_TIMER:
            if (operation >= 0)
                tick();
            return 0;
        case finished:
            received();
            return 0;
        case WM_CLOSE:
            if (operation >= 0) {
                closing = true;
                stop();
            } else if (!modal)
                DestroyWindow(hwnd);
            return 0;
        case WM_DESTROY:
            PostQuitMessage(0);
            return 0;
        }
        return DefWindowProcW(hwnd, msg, w, l);
    }
};
LRESULT CALLBACK procedure(HWND hwnd, UINT msg, WPARAM w, LPARAM l) {
    auto app = reinterpret_cast<Window *>(GetWindowLongPtrW(hwnd, GWLP_USERDATA));
    if (msg == WM_NCCREATE) {
        app = static_cast<Window *>(reinterpret_cast<CREATESTRUCTW *>(l)->lpCreateParams);
        app->hwnd = hwnd;
        SetWindowLongPtrW(hwnd, GWLP_USERDATA, reinterpret_cast<LONG_PTR>(app));
    }
    return app ? app->message(msg, w, l) : DefWindowProcW(hwnd, msg, w, l);
}
} // namespace

int WINAPI wWinMain(HINSTANCE instance, HINSTANCE, LPWSTR, int show) {
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_SYSTEM_AWARE);
    if (FAILED(CoInitializeEx(nullptr, COINIT_APARTMENTTHREADED)))
        return 1;
    INITCOMMONCONTROLSEX init{sizeof(init), ICC_PROGRESS_CLASS | ICC_STANDARD_CLASSES};
    InitCommonControlsEx(&init);
    WNDCLASSW cls{};
    cls.hInstance = instance;
    cls.lpszClassName = L"FilmkornDNG";
    cls.lpfnWndProc = procedure;
    cls.hCursor = LoadCursorW(nullptr, IDC_ARROW);
    cls.hIcon = LoadIconW(instance, MAKEINTRESOURCE(1));
    cls.hbrBackground = GetSysColorBrush(COLOR_WINDOW);
    RegisterClassW(&cls);
    Window app;
    auto hwnd =
        CreateWindowW(cls.lpszClassName, title, WS_CAPTION | WS_SYSMENU | WS_MINIMIZEBOX | WS_CLIPCHILDREN,
                      (GetSystemMetrics(SM_CXSCREEN) - 640) / 2, (GetSystemMetrics(SM_CYSCREEN) - 400) / 2,
                      640, 400, nullptr, nullptr, instance, &app);
    if (!hwnd)
        return 2;
    app.draw();
    ShowWindow(hwnd, show);
    int argc = 0;
    auto argv = CommandLineToArgvW(GetCommandLineW(), &argc);
    if (argv && argc == 2)
        app.select(argv[1]);
    LocalFree(argv);
    MSG msg{};
    while (GetMessageW(&msg, nullptr, 0, 0) > 0) {
        if (msg.message == WM_KEYDOWN) {
            if (msg.wParam == 'O' && GetKeyState(VK_CONTROL) < 0) {
                app.command(Choose);
                continue;
            }
            if (msg.wParam == VK_F1) {
                app.command(Help);
                continue;
            }
            if (msg.wParam == VK_RETURN && GetFocus() && GetParent(GetFocus()) == hwnd) {
                SendMessageW(GetFocus(), BM_CLICK, 0, 0);
                continue;
            }
        }
        if (!IsDialogMessageW(hwnd, &msg)) {
            TranslateMessage(&msg);
            DispatchMessageW(&msg);
        }
    }
    CoUninitialize();
    return 0;
}
