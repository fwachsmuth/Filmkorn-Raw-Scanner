import SwiftUI
import UniformTypeIdentifiers

private func shortPath(_ url: URL) -> String {
    (url.path as NSString).abbreviatingWithTildeInPath
}

struct FolderPath: View {
    let url: URL
    var openInFinder = false

    var body: some View {
        HStack(spacing: 8) {
            Image(systemName: "folder.fill").foregroundStyle(.cyan.gradient).font(.title3)
            Text(verbatim: shortPath(url)).lineLimit(1).truncationMode(.middle)
                .textSelection(.enabled).help(url.path)
                .frame(maxWidth: .infinity, alignment: .leading)
            if openInFinder {
                Button("Open in Finder") { NSWorkspace.shared.open(url) }.fixedSize()
            }
        }
    }
}

struct ConversionAlert: View {
    let request: Confirmation
    let cancel: () -> Void
    let accept: () -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 16) {
            Text(request.title).font(.title3.bold())
            FolderPath(url: request.source)
                .padding(10).background(.quaternary.opacity(0.5), in: RoundedRectangle(cornerRadius: 9))
            HStack(spacing: 10) {
                Spacer()
                Button("Cancel", action: cancel).keyboardShortcut(.cancelAction)
                Button(request.restoring ? "Restore" : "Convert", action: accept)
                    .buttonStyle(.borderedProminent)
            }
        }.padding(22).frame(width: 500)
    }
}

struct Content: View {
    @ObservedObject var model: Session
    private var showingResult: Bool {
        model.busy == nil && model.failure.isEmpty
            && (model.done != nil || model.result?.finished == true)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 18) {
            if model.busy != nil {
                working
            } else if !model.failure.isEmpty {
                stopped
            } else if let r = model.result {
                if showingResult { complete(r) } else { checked(r) }
            } else {
                empty
            }
        }
        .padding(.horizontal, 24).padding(.top, 16).padding(.bottom, 18)
        .frame(width: showingResult ? 420 : 672, alignment: .leading).fixedSize(horizontal: false, vertical: true)
        .background(Color(nsColor: .windowBackgroundColor))
        .overlay(
            RoundedRectangle(cornerRadius: 14).stroke(Color.accentColor, lineWidth: model.dropping ? 3 : 0)
        )
        .onDrop(of: [UTType.fileURL], isTargeted: $model.dropping) { providers in
            guard model.busy == nil, providers.count == 1, let item = providers.first else { return false }
            _ = item.loadObject(ofClass: URL.self) { url, _ in
                if let url { DispatchQueue.main.async { model.select(url) } }
            }
            return true
        }
        .sheet(
            item: Binding(get: { model.confirmation }, set: { if $0 == nil { model.cancelConfirmation() } })
        ) { request in
            ConversionAlert(request: request, cancel: model.cancelConfirmation) { model.accept(request) }
        }
        .sheet(isPresented: $model.problems) {
            VStack(alignment: .leading, spacing: 16) {
                Text("Files to review").font(.title2.bold())
                ScrollView {
                    Text(model.result?.issues ?? "").font(.body.monospaced()).textSelection(.enabled)
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                HStack {
                    Spacer()
                    Button("Done") { model.problems = false }.keyboardShortcut(.defaultAction)
                }
            }.frame(width: 580, height: 350).padding(20)
        }
    }
    @ViewBuilder var empty: some View {
        Text(introduction).font(.system(size: 14)).fixedSize(horizontal: false, vertical: true)
        VStack(alignment: .leading, spacing: 5) {
            Text("Scans made with Filmkorn Scanner firmware 1.1 or later are ready to use.")
            Text("Scans made with 1.0.0 or earlier need tag correction.")
            Text("What matters is the firmware used when you scanned the film.").bold().padding(.top, 2)
        }.foregroundStyle(.secondary)
        folder(nil)
        recursive
        divider
        HStack {
            restore
            Spacer()
            help
        }
    }
    var divider: some View { Divider().padding(.horizontal, -24) }
    var help: some View {
        Button {
            model.help()
        } label: {
            Image(systemName: "questionmark.circle").font(.title3)
        }
        .buttonStyle(.plain).help("Filmkorn DNG Tool Help").accessibilityLabel("Help")
    }
    var recursive: some View {
        Toggle(
            "Include subfolders",
            isOn: Binding(
                get: { model.recursive },
                set: { value in
                    model.recursive = value
                    if let source = model.source { model.select(source, preserveMode: true) }
                })
        ).toggleStyle(.checkbox).help("Treat each folder containing DNGs as a separate sequence.")
    }
    var restore: some View {
        Button("Restore Original Tags…") { model.choose(.restore) }.buttonStyle(.link)
    }
    func folder(_ source: URL?) -> some View {
        HStack(spacing: 16) {
            Image(systemName: "folder.fill").font(.system(size: 42)).foregroundStyle(.cyan.gradient)
                .overlay(
                    Image(systemName: source == nil ? "arrow.down" : "film").font(.headline)
                        .foregroundStyle(.blue).offset(y: 3))
            VStack(alignment: .leading, spacing: 5) {
                Text(source == nil ? "Drop a scan folder here" : model.name)
                    .font(.system(size: 16, weight: .semibold)).lineLimit(1).truncationMode(.middle)
                Text(source.map(shortPath) ?? "We’ll check every frame without changing any files.")
                    .foregroundStyle(.secondary).lineLimit(2).truncationMode(.middle)
                    .help(source?.path ?? "You can also drop a collection of scans.")
            }
            Spacer(minLength: 0)
            if source == nil {
                Button("Choose Folder…") { model.choose(.check) }.keyboardShortcut(.defaultAction)
                    .controlSize(.large).buttonStyle(.borderedProminent)
            } else {
                Button("Choose Folder…") { model.choose(.check) }
            }
        }
        .padding(.horizontal, 18).frame(height: source == nil ? 110 : 78)
        .background(.background.opacity(0.55), in: RoundedRectangle(cornerRadius: 11))
        .overlay(
            RoundedRectangle(cornerRadius: 11).stroke(
                .secondary.opacity(0.55), style: StrokeStyle(lineWidth: 1, dash: [5, 4])))
    }
    func stat(_ n: Int32, _ caption: String) -> some View {
        VStack(spacing: 3) {
            Text(count(n)).font(.system(size: 18, weight: .semibold)).monospacedDigit()
            Text(caption).foregroundStyle(.secondary)
        }.frame(maxWidth: .infinity)
    }
    @ViewBuilder func checked(_ r: Report) -> some View {
        folder(model.source)
        HStack {
            if r.recovery == 0 { recursive }
            if r.subfolders && !r.recursive { Text("Top folder only").foregroundStyle(.secondary) }
            Spacer()
            Text(r.summary).foregroundStyle(.secondary)
        }
        HStack {
            Label(
                !r.clear ? "Check these files" : r.pending ? "Unfinished changes" : "Needs correction",
                systemImage: r.clear ? "info.circle.fill" : "exclamationmark.circle.fill"
            )
            .font(.system(size: 17, weight: .semibold)).foregroundStyle(
                .primary, r.clear ? Color.accentColor : .orange)
            Spacer()
            if !r.clear { Button("Show Problems…") { model.problems = true } }
        }
        HStack {
            stat(r.eligible, "To correct")
            Divider()
            stat(r.ready, "Already correct")
            Divider()
            stat(r.unsupported, "Unsupported")
            Divider()
            stat(r.damaged, "Damaged")
        }.fixedSize(horizontal: false, vertical: true)
        if !r.clear {
            Text("Resolve the reported problems and check the folder again. No files have been changed.")
            Text(r.issues.components(separatedBy: "\n").first ?? "").lineLimit(2).foregroundStyle(.secondary)
            divider
            HStack {
                restore
                Spacer()
                Button("Check Again") { model.select(model.source!) }
            }
        } else {
            VStack(alignment: .leading, spacing: 13) {
                if r.pending {
                    Text("Finish correcting this selection or restore its original tags.").bold()
                    if !r.writable { Text(r.limit).foregroundStyle(.red) }
                    recoveryRow(r)
                } else {
                    VStack(alignment: .leading, spacing: 6) {
                        radio(true, "Fix originals").disabled(!r.writable)
                        Text(
                            r.writable
                                ? "This is safe. You can still revert it later, if ever needed." : r.limit
                        )
                        .foregroundStyle(.secondary).padding(.leading, 24)
                        if model.inPlace {
                            if r.recovery != 0 {
                                recoveryRow(r).padding(.leading, 24)
                            } else {
                                FolderPath(url: model.recovery).padding(.leading, 24)
                            }
                        }
                    }
                    Divider()
                    VStack(alignment: .leading, spacing: 6) {
                        radio(false, "Fix a copy")
                        VStack(alignment: .leading, spacing: 8) {
                            Text(
                                "Keeps the originals and your existing Resolve projects’ appearance unchanged."
                            )
                            .foregroundStyle(.secondary)
                            if !model.inPlace {
                                if let destination = model.destination {
                                    FolderPath(
                                        url: destination.appendingPathComponent(
                                            r.recursive ? "Scans" : "frames"))
                                }
                                if !model.destinationError.isEmpty {
                                    Text(model.destinationError).foregroundStyle(.red).lineLimit(3)
                                } else if model.destination != nil {
                                    Text("\(storage(r.needed)) needed  ·  \(storage(r.available)) available")
                                        .foregroundColor(r.needed > r.available ? .red : .secondary)
                                } else {
                                    Text("About \(storage(r.bytes)) needed").foregroundStyle(.secondary)
                                }
                                if r.recursive {
                                    Text("Keeps the folder structure and copies ready scans unchanged.")
                                        .foregroundStyle(.secondary)
                                }
                            }
                        }.padding(.leading, 24)
                    }
                }
            }.frame(maxWidth: .infinity, alignment: .leading).padding(16)
                .background(.background, in: RoundedRectangle(cornerRadius: 11))
                .overlay(RoundedRectangle(cornerRadius: 11).stroke(.quaternary))
            Text("Only metadata is changed. Actual scanned pixels are untouched.")
                .foregroundStyle(.secondary)
            divider
            HStack {
                if r.pending {
                    Button("Restore Original Tags…") { model.confirm(true) }.disabled(!r.writable)
                } else {
                    restore
                }
                help
                Spacer()
                if model.inPlace || r.pending {
                    Button(r.pending ? "Resume Correction…" : "Fix Originals…") { model.confirm(false) }
                        .disabled(!r.writable)
                } else if model.destination == nil {
                    Button("Choose Destination…") { model.choose(.destination) }.keyboardShortcut(
                        .defaultAction)
                } else {
                    Button("Change Destination…") { model.choose(.destination) }
                    Button("Fix Copy") { model.run(.copy) }.keyboardShortcut(.defaultAction)
                        .disabled(r.needed > r.available)
                }
            }
        }
    }
    func radio(_ value: Bool, _ label: String) -> some View {
        Button {
            model.inPlace = value
        } label: {
            HStack(spacing: 8) {
                Image(systemName: model.inPlace == value ? "circle.inset.filled" : "circle")
                    .foregroundStyle(model.inPlace == value ? Color.accentColor : Color.secondary)
                Text(label).font(.system(size: 15, weight: .semibold))
            }
        }.buttonStyle(.plain).accessibilityValue(model.inPlace == value ? "Selected" : "Not selected")
    }
    @ViewBuilder var working: some View {
        let p = model.info
        HStack {
            Text(model.stopping ? "Stopping safely…" : p.stage).font(.title3.bold())
            Spacer()
            Text(model.name).foregroundStyle(.secondary).lineLimit(1)
        }
        if p.total > 0 {
            ProgressView(value: Double(p.current), total: Double(p.total))
        } else {
            ProgressView().progressViewStyle(.linear)
        }
        HStack {
            Text(
                p.total > 0
                    ? "\(p.current.formatted()) of \(p.total.formatted()) frames"
                    : "\(p.current.formatted()) frames found"
            )
            .monospacedDigit().fixedSize()
            Spacer()
            Text(p.file).lineLimit(1).truncationMode(.middle)
        }.foregroundStyle(.secondary)
        divider
        HStack {
            if model.busy == .copy { Text("You can resume later with the same source and destination.") }
            if model.busy == .correct || model.busy == .restore {
                Text("Keep the drive connected until the operation stops.")
            }
            Spacer()
            Button("Cancel") { model.stop() }.keyboardShortcut(.cancelAction).disabled(model.stopping)
        }
    }
    @ViewBuilder var stopped: some View {
        let cancelled = model.failure == "Cancelled"
        let emptyFolder = model.failedOperation == .check && model.result?.noFrames == true
        Label(
            cancelled ? "Cancelled" : emptyFolder ? "No DNGs in this folder" : "Couldn’t finish",
            systemImage: cancelled ? "pause.circle" : emptyFolder ? "folder" : "exclamationmark.triangle"
        )
        .font(.title2.bold())
        if !cancelled { Text(model.failure).textSelection(.enabled).lineLimit(6) }
        if model.failedOperation == .copy {
            Text(cancelled ? "To resume the copy, use the same source and destination."
                           : "Do not import this copy.").foregroundStyle(.secondary)
        } else if model.failedOperation == .correct || model.failedOperation == .restore {
            Text("Keep the recovery folder and check this scan again to continue.").foregroundStyle(
                .secondary)
        }
        if let source = model.source { Text(shortPath(source)).lineLimit(2).truncationMode(.middle) }
        if let dest = model.destination {
            Text("Destination  " + shortPath(dest)).lineLimit(2).truncationMode(.middle)
        }
        divider
        HStack {
            Button("Choose Folder…") { model.choose(.check) }
            if model.source != nil { recursive }
            Spacer()
            Button("Start Over") { model.startOver() }
            Button("Check Again") {
                model.select(model.source!, keep: model.failedOperation != .copy || cancelled,
                             preserveMode: true)
            }.keyboardShortcut(.defaultAction)
        }
    }
    func recoveryRow(_ r: Report) -> some View {
        VStack(alignment: .leading, spacing: 6) {
            Text(
                r.recoveryBytes >= 0
                    ? "Recovery folder  ·  \(storage(r.recoveryBytes)) on disk" : "Recovery folder"
            )
            .foregroundStyle(.secondary)
            FolderPath(url: model.recovery, openInFinder: true)
        }
    }

    @ViewBuilder func complete(_ r: Report) -> some View {
        HStack(spacing: 14) {
            Image(systemName: "checkmark.circle.fill").font(.system(size: 38)).foregroundStyle(.green)
            VStack(alignment: .leading, spacing: 4) {
                Text(model.done == nil ? "Ready to use" :
                    model.done == .restore ? "Original tags restored" : "All done!")
                    .font(.title2.bold())
                if model.done == nil {
                    Text(r.summary + "  ·  Files unchanged.").foregroundStyle(.secondary)
                }
                if model.done == .correct || model.done == .restore || (model.done == nil && r.recovery == 1) {
                    HStack(spacing: 6) {
                        Button("Recovery folder") { NSWorkspace.shared.open(model.recovery) }
                            .buttonStyle(.link)
                        if r.recoveryBytes >= 0 {
                            Text("·  \(storage(r.recoveryBytes)) on disk").foregroundStyle(.secondary)
                        }
                    }
                }
            }
        }
        if r.subfolders && !r.recursive && model.done == nil && r.recovery == 0 { recursive }
        divider
        HStack {
            Spacer()
            Button("Quit") { NSApp.terminate(nil) }
            Button("Convert more") { model.startOver() }.keyboardShortcut(.defaultAction)
        }
    }
}
