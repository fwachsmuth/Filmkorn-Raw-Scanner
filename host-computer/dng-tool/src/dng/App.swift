import SwiftUI
import UniformTypeIdentifiers

@main
struct FilmkornApp: App {
    @StateObject private var model = Session()
    var body: some Scene {
        Window("Filmkorn DNG Tool", id: "roll") {
            Content(model: model)
                .onOpenURL { model.select($0) }
        }
        .windowResizability(.contentSize)
        .commands {
            CommandGroup(replacing: .newItem) {
                Button("Choose Folder…") { model.choose(.check) }.keyboardShortcut("o").disabled(
                    model.busy != nil)
            }
            CommandGroup(replacing: .help) {
                Button("Filmkorn DNG Tool Help") { model.help() }.keyboardShortcut("?")
            }
        }
    }
}
