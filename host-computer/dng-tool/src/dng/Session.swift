import AppKit
import SwiftUI

let guidance =
    "Scans made with Filmkorn Scanner firmware 1.1 or later are ready to use. Scans made with 1.0.0 or earlier need tag correction. What matters is the firmware used when you scanned the film."
let introduction = """
    Due to a bug, scans made with the Filmkorn Raw Scanner Firmware 1.0 or below can cause flicker and color changes that actually don’t exist on the scanned film.

    This tool corrects such older scans. After correction, every frame will look exactly like on your film. No re-scanning necessary.
    """
let recoveryHelp =
    "To undo the correction, choose Restore Original Tags… and select the Filmkorn Recovery folder. It saves the tags only, so keep a separate backup of your pictures."

func count(_ n: Int32) -> String { Int(n).formatted(.number.locale(Locale(identifier: "en_US"))) }
func storage(_ n: Int64) -> String { ByteCountFormatter.string(fromByteCount: n, countStyle: .file) }

struct ProgressInfo {
    var stage = "Checking folder"
    var current = 0
    var total = 0
    var file = ""
}
struct Report {
    var total, restoreCount, eligible, ready, unsupported, damaged, width, folders, targets: Int32
    var recursive, subfolders, noFrames, pending, writable: Bool
    var recovery: Int32
    var bytes, available, needed, recoveryBytes: Int64
    var error, issues, limit: String
    init(_ r: FKResult) {
        total = r.total
        restoreCount = r.restoreCount
        eligible = r.eligible
        ready = r.ready
        unsupported = r.unsupported
        damaged = r.damaged
        width = r.width
        folders = r.folders
        targets = r.targets
        recursive = r.recursive != 0
        subfolders = r.subfolders != 0
        noFrames = r.noFrames != 0
        pending = r.pending != 0
        writable = r.writable != 0
        recovery = r.recovery
        bytes = r.bytes
        available = r.available
        needed = r.needed
        recoveryBytes = r.recoveryBytes
        error = String(cString: r.error)
        issues = String(cString: r.issues)
        limit = String(cString: r.limit)
    }
    var clear: Bool { issues.isEmpty && error.isEmpty }
    var finished: Bool { clear && eligible == 0 && !pending }
    var resolution: String { width == 4056 ? "4K" : width == 2028 ? "2K" : width == -1 ? "2K + 4K" : "DNG" }
    var summary: String {
        let n = total
        return resolution + "  ·  " + count(n) + (n == 1 ? " frame" : " frames")
            + (recursive ? "  ·  " + count(folders) + (folders == 1 ? " folder" : " folders") : "")
    }
}
enum Operation: Int32 {
    case check = 0
    case destination, copy, correct, restore
}
struct Confirmation: Identifiable {
    let id = UUID()
    let source: URL
    let restoring: Bool
    let frames: Int32
    var title: String {
        if frames == 0 { return "Finish verification?" }
        let noun = frames == 1 ? "frame" : "frames"
        let number = count(frames)
        return restoring
            ? "Restore original tags for \(number) \(noun)?" : "Convert \(number) original \(noun)?"
    }
}

private func progress(
    _ context: UnsafeMutableRawPointer?, _ stage: UnsafePointer<CChar>?,
    _ done: Int32, _ total: Int32, _ name: UnsafePointer<CChar>?
) {
    guard let context, let stage, let name else { return }
    let session = Unmanaged<Session>.fromOpaque(context).takeUnretainedValue()
    let info = ProgressInfo(
        stage: String(cString: stage), current: Int(done), total: Int(total), file: String(cString: name))
    DispatchQueue.main.async { session.info = info }
}
final class Session: ObservableObject, @unchecked Sendable {
    private let engine = fk_create()!
    private let queue = DispatchQueue(label: "org.filmkorn.dng.files", qos: .userInitiated)
    @Published var source: URL?
    @Published var destination: URL?
    @Published var result: Report?
    @Published var recursive = false
    @Published var inPlace = true
    @Published private(set) var confirmation: Confirmation?
    @Published var info = ProgressInfo()
    @Published var busy: Operation?
    @Published var stopping = false
    @Published var failure = ""
    @Published var done: Operation?
    @Published var destinationError = ""
    @Published var dropping = false
    @Published var problems = false
    @Published private(set) var failedOperation: Operation?
    private var activity: NSObjectProtocol?
    deinit { fk_free(engine) }
    var recovery: URL { source!.appendingPathComponent("Filmkorn Recovery", isDirectory: true) }
    var name: String {
        guard let source else { return "" }
        return source.lastPathComponent.lowercased() == "frames"
            ? source.deletingLastPathComponent().lastPathComponent : source.lastPathComponent
    }
    func select(_ url: URL, restoring: Bool = false, keep: Bool = false, preserveMode: Bool = false) {
        guard busy == nil, confirmation == nil, url.isFileURL else { return }
        var folder = url
        let record = folder.lastPathComponent == "Filmkorn Recovery"
        if record { folder = folder.deletingLastPathComponent() }
        source = folder
        if !keep { destination = nil }
        done = nil
        failure = ""
        result = nil
        if !keep && !preserveMode { inPlace = true }
        destinationError = ""
        run(.check, restoring: restoring || record)
    }
    func choose(_ op: Operation) {
        guard busy == nil, confirmation == nil else { return }
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = op == .destination
        panel.resolvesAliases = false
        panel.allowsMultipleSelection = false
        switch op {
        case .restore:
            panel.message = "Choose Filmkorn Recovery or the original folder containing it."
        case .destination:
            panel.message =
                "Choose an empty folder outside the scan, or the same destination to resume a copy."
            panel.directoryURL = source?.deletingLastPathComponent()
        default:
            panel.message =
                recursive
                ? "Choose a folder of scans. Subfolders will be included."
                : "Choose a roll or its frames folder."
        }
        panel.prompt = op == .destination ? "Use Destination" : "Check Folder"
        if panel.runModal() == .OK, let url = panel.url {
            if op == .destination {
                destination = url
                run(.destination)
            } else {
                select(url, restoring: op == .restore)
            }
        }
    }
    func stop() {
        stopping = true
        fk_cancel(engine)
    }
    func run(_ op: Operation, restoring: Bool = false) {
        guard busy == nil, let source else { return }
        busy = op
        stopping = false
        failure = ""
        failedOperation = nil
        done = nil
        info = ProgressInfo(stage: op == .destination ? "Checking destination" : "Checking folder")
        activity = ProcessInfo.processInfo.beginActivity(
            options: [.userInitiated, .idleSystemSleepDisabled],
            reason: "Preparing Filmkorn DNGs")
        fk_reset(engine)
        let path = source.path
        let dest = destination?.path ?? ""
        let tree = recursive
        queue.async { [self] in
            var raw = fk_run(
                engine, op.rawValue, tree ? 1 : 0, path, dest, progress,
                Unmanaged.passUnretained(self).toOpaque())
            let useChild = op == .check && !restoring && raw.noFrames != 0 && raw.useFramesChild != 0
            let frames = source.appendingPathComponent("frames", isDirectory: true)
            if useChild {
                raw = fk_run(
                    engine, op.rawValue, 0, frames.path, dest, progress,
                    Unmanaged.passUnretained(self).toOpaque())
            }
            let report = Report(raw)
            DispatchQueue.main.async {
                if useChild { self.source = frames }
                self.received(report, op, restoring: restoring)
            }
        }
    }
    private func received(_ r: Report, _ op: Operation, restoring: Bool) {
        if let activity {
            ProcessInfo.processInfo.endActivity(activity)
            self.activity = nil
        }
        busy = nil
        stopping = false
        if op == .destination {
            destinationError = r.error
            if r.error.isEmpty { result = r } else { destination = nil }
            return
        }
        if !r.error.isEmpty {
            failedOperation = op
            if op == .check { result = r }
            failure =
                restoring && r.noFrames
                ? "Choose the Filmkorn Recovery folder saved with your scan." : r.error
            return
        }
        result = r
        recursive = r.recursive
        if op == .check {
            if !r.writable || destination != nil { inPlace = false }
            if restoring {
                if !r.clear { return }
                if r.recovery == 0 {
                    failure =
                        "This folder has no recovery record. Choose the original Filmkorn Recovery folder."
                } else if r.recovery == 2 {
                    failure = "The original tags have already been restored."
                } else if !r.writable {
                    failure = r.limit
                } else {
                    confirm(true)
                }
            } else if destination != nil && r.clear && !r.finished && !r.pending {
                run(.destination)
            }
        } else {
            done = op
        }
    }
    func confirm(_ restore: Bool) {
        guard let r = result, let source, busy == nil, confirmation == nil, r.writable, r.clear else {
            return
        }
        confirmation = Confirmation(
            source: source, restoring: restore,
            frames: restore ? r.restoreCount : r.eligible)
    }
    func cancelConfirmation() { confirmation = nil }
    func accept(_ request: Confirmation) {
        guard confirmation?.id == request.id, source == request.source, busy == nil else { return }
        confirmation = nil
        run(request.restoring ? .restore : .correct)
    }
    func help() {
        let a = NSAlert()
        a.messageText = "Preparing Filmkorn scans"
        a.informativeText =
            guidance
            + "\n\nDrop a roll or its frames folder. Turn on Include subfolders for a collection. Each folder should contain one numbered sequence.\n\nTo resume, select the same source and destination. For an interrupted in-place change, check the original folder and choose to finish or restore.\n\n"
            + recoveryHelp
        a.runModal()
    }
    func startOver() {
        source = nil
        result = nil
        destination = nil
        done = nil
        failure = ""
        inPlace = true
        recursive = false
        failedOperation = nil
        destinationError = ""
    }
}
