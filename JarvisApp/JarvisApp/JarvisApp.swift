import AppKit
import SwiftUI

@main
struct JarvisApp: App {
    @StateObject private var viewModel: JarvisViewModel
    @StateObject private var floatingController: FloatingOrbController
    @StateObject private var hotkey = HotkeyManager()

    init() {
        let viewModel = JarvisViewModel()
        _viewModel = StateObject(wrappedValue: viewModel)
        _floatingController = StateObject(
            wrappedValue: FloatingOrbController(viewModel: viewModel)
        )
    }

    var body: some Scene {
        WindowGroup {
            MainView(viewModel: viewModel, floatingController: floatingController)
                .frame(minWidth: 900, minHeight: 700)
                .background {
                    WindowAttachment { window in
                        floatingController.attachMainWindow(window)
                    }
                }
                .onAppear {
                    hotkey.isEnabled = { viewModel.settings.pushToTalk }
                    hotkey.onPushToTalk = {
                        if viewModel.settings.pushToTalk {
                            viewModel.startListening()
                        }
                    }
                    hotkey.onPushToTalkRelease = {
                        if viewModel.settings.pushToTalk, viewModel.state == .listening {
                            viewModel.stopListening()
                        }
                    }
                    hotkey.install()
                }
        }
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 1180, height: 820)

        MenuBarExtra {
            Button("Abrir Jarvis") {
                floatingController.restoreMainWindow()
            }
            Button(floatingController.isFloating ? "Fechar orbe flutuante" : "Mostrar orbe flutuante") {
                floatingController.toggle()
            }
            Button("Começar a Ouvir") {
                viewModel.startListening()
            }
            .disabled(!viewModel.canStartInteraction)
            Button("Interromper") {
                viewModel.stopEverything()
            }
            .disabled(!viewModel.canInterrupt)
            Divider()
            Text("Backend: \(viewModel.backendStatus.label)")
            Divider()
            Button("Sair") {
                viewModel.stopEverything()
                NSApplication.shared.terminate(nil)
            }
        } label: {
            Image(systemName: viewModel.state == .idle ? "circle.hexagongrid.fill" : "waveform")
        }

        Settings {
            SettingsView(settings: viewModel.settings, viewModel: viewModel)
        }
    }
}

/// Push-to-talk: segura ⌥+Space para ouvir, solta para processar.
///
/// O monitor global só recebe eventos de outros apps (e exige permissão de
/// Acessibilidade); o local cobre o Jarvis em foco e consome o evento para o
/// composer não receber o espaço especial do ⌥+Space.
@MainActor
final class HotkeyManager: ObservableObject {
    static let spaceKeyCode: UInt16 = 49

    var onPushToTalk: (() -> Void)?
    var onPushToTalkRelease: (() -> Void)?
    /// Quando falso, o atalho é ignorado e o evento segue normalmente.
    var isEnabled: () -> Bool = { true }

    private var globalMonitor: Any?
    private var localMonitor: Any?
    private(set) var isHeld = false

    func install() {
        if globalMonitor == nil {
            globalMonitor = NSEvent.addGlobalMonitorForEvents(matching: [.keyDown, .keyUp]) { [weak self] event in
                let type = event.type
                let keyCode = event.keyCode
                let option = event.modifierFlags.contains(.option)
                Task { @MainActor [weak self] in
                    _ = self?.handle(type: type, keyCode: keyCode, option: option)
                }
            }
        }
        if localMonitor == nil {
            localMonitor = NSEvent.addLocalMonitorForEvents(matching: [.keyDown, .keyUp]) { [weak self] event in
                guard let self else { return event }
                let consumed = MainActor.assumeIsolated {
                    self.handle(
                        type: event.type,
                        keyCode: event.keyCode,
                        option: event.modifierFlags.contains(.option)
                    )
                }
                return consumed ? nil : event
            }
        }
    }

    func uninstall() {
        for monitor in [globalMonitor, localMonitor].compactMap({ $0 }) {
            NSEvent.removeMonitor(monitor)
        }
        globalMonitor = nil
        localMonitor = nil
    }

    /// Retorna true quando o evento pertence ao atalho (e deve ser consumido).
    @discardableResult
    func handle(type: NSEvent.EventType, keyCode: UInt16, option: Bool) -> Bool {
        guard keyCode == Self.spaceKeyCode else { return false }
        switch type {
        case .keyDown:
            guard option, isEnabled() else { return false }
            if !isHeld {
                isHeld = true
                onPushToTalk?()
            }
            return true // inclui auto-repeat enquanto segura
        case .keyUp:
            // Solta o Space mesmo se o ⌥ já foi liberado antes; senão ficava preso ouvindo.
            guard isHeld else { return false }
            isHeld = false
            onPushToTalkRelease?()
            return true
        default:
            return false
        }
    }
}
