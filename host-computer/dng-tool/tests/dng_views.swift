import AppKit
// Offscreen screenshots of the application's actual SwiftUI content. This test
// runs against disposable fixtures from check_dng_app.py --demo, never user rolls.
import SwiftUI

@main
struct Screenshots {
    @MainActor static func main() throws {
        let app = NSApplication.shared
        app.setActivationPolicy(.prohibited)
        app.appearance = NSAppearance(named: .aqua)
        let cwd = URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
        let base = cwd.appendingPathComponent("build/dng-tool")
        let folder = base.appendingPathComponent("Screenshots")
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let source = URL(fileURLWithPath: CommandLine.arguments[1]).standardizedFileURL
        precondition(
            source.deletingLastPathComponent().path == base.path
                && source.lastPathComponent.hasPrefix("trial-"))
        let session = Session()
        func capture<V: View>(_ name: String, _ content: V, alert: Bool = false) throws {
            let view = NSHostingView(rootView: content)
            let size = view.fittingSize
            let window = NSWindow(
                contentRect: NSRect(origin: .zero, size: size),
                styleMask: alert ? [.borderless] : [.titled, .closable, .miniaturizable], backing: .buffered,
                defer: false)
            window.title = "Filmkorn DNG Tool"
            window.contentView = view
            window.layoutIfNeeded()
            guard let frame = view.superview,
                let rep = frame.bitmapImageRepForCachingDisplay(in: frame.bounds)
            else {
                fatalError("No window content")
            }
            frame.cacheDisplay(in: frame.bounds, to: rep)
            let png = rep.representation(using: .png, properties: [:])!
            try png.write(to: folder.appendingPathComponent(name + ".png"))
            print(name, size)
        }
        func capture(_ name: String) throws { try capture(name, Content(model: session)) }
        let job = fk_create()!
        defer { fk_free(job) }
        func report(_ op: Operation) -> Report {
            let r = Report(
                fk_run(job, op.rawValue, 1, session.source!.path, session.destination!.path, nil, nil))
            precondition(r.clear, r.error + r.issues)
            return r
        }
        try capture("1-Start")
        func waitForResult() {
            let deadline = Date().addingTimeInterval(10)
            while session.busy != nil && Date() < deadline {
                RunLoop.main.run(until: Date().addingTimeInterval(0.01))
            }
            precondition(session.busy == nil)
        }
        func checkSelection(_ folder: URL, restoring: Bool = false) {
            session.select(folder, restoring: restoring)
            waitForResult()
        }
        let collection = source.appendingPathComponent("Collection")
        let roll = collection.appendingPathComponent("Roll A")
        checkSelection(collection)
        precondition(session.result?.noFrames == true && session.failedOperation == .check)
        try capture("5-Collection-Hint")
        checkSelection(roll, restoring: true)
        precondition(!session.failure.isEmpty)
        checkSelection(roll)
        precondition(session.source?.path == roll.appendingPathComponent("frames").path)
        precondition(session.failure.isEmpty && session.result?.eligible == 2 && !session.recursive)
        precondition(session.inPlace && session.destination == nil)
        try capture("6-Single-Roll")
        session.confirm(false)
        let request = session.confirmation!
        precondition(request.frames == 2 && !request.restoring)
        try capture("7-Confirmation", ConversionAlert(request: request, cancel: {}, accept: {}), alert: true)
        session.cancelConfirmation()
        session.accept(request)
        precondition(session.busy == nil && !FileManager.default.fileExists(atPath: session.recovery.path))
        session.inPlace = false
        try capture("8-Choose-Destination")
        session.inPlace = true
        session.confirm(false)
        session.accept(session.confirmation!)
        waitForResult()
        precondition(session.done == .correct && session.result!.recoveryBytes > 0)
        let allocated = session.result!.recoveryBytes
        try capture("9-Originals-Verified")
        let recovery = session.recovery
        session.startOver()
        precondition(session.done == nil && session.source == nil && session.result == nil)
        checkSelection(roll)
        precondition(session.result?.recoveryBytes == allocated && session.result?.finished == true)
        try capture("10-Already-Ready")
        session.startOver()
        checkSelection(recovery, restoring: true)
        precondition(session.confirmation?.restoring == true)
        session.accept(session.confirmation!)
        waitForResult()
        precondition(session.done == .restore && session.result?.recoveryBytes == allocated)
        try capture("11-Restored")
        session.startOver()
        // Use another fixture for the batch so it has no nested recovery record.
        let batch = source.appendingPathComponent("Batch")
        try FileManager.default.createDirectory(at: batch, withIntermediateDirectories: false)
        for name in ["Roll A", "Roll B"] {
            let original = collection.appendingPathComponent(name + "/frames")
            let target = batch.appendingPathComponent(name + "/frames")
            try FileManager.default.createDirectory(at: target, withIntermediateDirectories: true)
            for file in try FileManager.default.contentsOfDirectory(
                at: original, includingPropertiesForKeys: nil)
            where file.pathExtension == "dng" {
                try FileManager.default.copyItem(
                    at: file, to: target.appendingPathComponent(file.lastPathComponent))
            }
        }
        session.source = batch
        session.destination = source.appendingPathComponent("Collection Copy")
        session.recursive = true
        session.result = report(.check)
        session.inPlace = false
        session.result = report(.destination)
        try capture("2-Collection")
        session.inPlace = true
        try capture("3-Warning")
        session.inPlace = false
        session.result = report(.copy)
        session.done = .copy
        try capture("4-Verified")
        session.startOver()
        precondition(session.done == nil && session.result == nil && session.destination == nil)
        precondition(session.source == nil && !session.recursive && session.inPlace)
    }
}
