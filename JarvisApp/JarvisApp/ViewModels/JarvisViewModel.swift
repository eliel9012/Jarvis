import Combine
import Foundation
import SwiftUI

/// Orquestra a conversa: microfone → STT → LLM → TTS → reprodução.
@MainActor
final class JarvisViewModel: ObservableObject {
    @Published var state: JarvisState = .idle
    @Published var messages: [ChatMessage] = []
    @Published var backendStatus: BackendManager.Status = .connecting
    @Published var footerModels = "Qwen 3.5 9B • Kokoro Alex pt-BR • Whisper Turbo"

    var backendOnline: Bool { backendStatus == .online }
    var canStartInteraction: Bool {
        guard backendOnline else { return false }
        if state == .idle { return true }
        if case .error = state { return true }
        return false
    }
    var canInterrupt: Bool {
        state != .idle && !isErrorState
    }

    private var isErrorState: Bool {
        if case .error = state { return true }
        return false
    }

    let settings = AppSettings()
    let microphone = MicrophoneManager()
    let audioPlayer = AudioPlayerManager()
    let backendManager = BackendManager()
    let models = ModelManager()
    let historyStore = HistoryStore()
    let client = BackendClient.shared

    private var history: [ChatMessage] = []
    private var cancellables = Set<AnyCancellable>()
    private var responseTask: Task<Void, Never>?

    func start() {
        #if DEBUG
        if ProcessInfo.processInfo.arguments.contains("--ui-preview") {
            loadUIPreview()
            return
        }
        #endif
        backendManager.$status
            .receive(on: DispatchQueue.main)
            .assign(to: \.backendStatus, on: self)
            .store(in: &cancellables)
        backendManager.startMonitoring()
        microphone.onSilenceDetected = { [weak self] in
            self?.stopListening()
        }
        Task {
            if let config = try? JSONSerialization.jsonObject(
                with: Data(contentsOf: configURL)
            ) as? [String: Any],
               let llm = config["llm"] as? [String: Any] {
                let q = llm["model"] as? String ?? "Qwen 3.5 9B"
                let tts = config["tts"] as? [String: Any]
                let voice = tts?["voice"] as? String ?? "pm_alex"
                let ttsLabel = switch voice {
                case "pm_alex": "Kokoro Alex pt-BR"
                case "pm_santa": "Kokoro Santa pt-BR"
                case "pf_dora": "Kokoro Dora pt-BR"
                default: "Kokoro pt-BR"
                }
                footerModels = "\(q) • \(ttsLabel) • Whisper Turbo"
            }
        }
    }

    #if DEBUG
    /// Estado determinístico usado apenas nas capturas de validação visual.
    private func loadUIPreview() {
        backendStatus = .online
        state = .listening
        let previewMessages = [
            ChatMessage(role: "user", content: "Qual é a minha próxima reunião?", source: .stt),
            ChatMessage(role: "assistant", content: "Sua próxima reunião é às 14h30, com a equipe de produto.", source: .assistant),
            ChatMessage(role: "user", content: "Prepare um resumo antes.", source: .typed)
        ]
        messages = previewMessages
        history = previewMessages
    }
    #endif

    private var configURL: URL {
        let base = NSString(string: "~/Developer/Jarvis").expandingTildeInPath
        return URL(fileURLWithPath: base).appendingPathComponent("Config/config.json")
    }

    // MARK: - Listening

    func startListening() {
        guard backendOnline else {
            state = .error("Backend offline")
            return
        }
        guard canStartInteraction else { return }
        Task {
            let granted = await microphone.requestPermission()
            guard granted else {
                state = .error("Permissão de microfone negada")
                return
            }
            state = .listening
            microphone.startRecording()
        }
    }

    func stopListening() {
        guard state == .listening else { return }
        processCapture()
    }

    func stopEverything() {
        responseTask?.cancel()
        responseTask = nil
        audioPlayer.stop()
        if state == .listening, let url = microphone.stopRecording() {
            // Captura cancelada: nunca é transcrita, então não fica no tmp.
            TemporaryAudioFiles.finishCapture(url, keep: settings.keepAudio)
        } else {
            _ = microphone.stopRecording()
        }
        if state != .idle { state = .idle }
    }

    // MARK: - Pipeline de voz

    /// O WAV fica neste Mac e é transcrito pelo Whisper MLX no backend local.
    private func processCapture() {
        guard let url = microphone.stopRecording() else { return }
        let keepAudio = settings.keepAudio
        responseTask?.cancel()
        responseTask = Task {
            defer {
                responseTask = nil
                TemporaryAudioFiles.finishCapture(url, keep: keepAudio)
            }
            state = .transcribing
            do {
                let transcript = try await client.stt(file: url).text
                guard !transcript.isEmpty else {
                    state = .idle
                    return
                }
                await respond(to: transcript, source: .stt)
            } catch is CancellationError {
                state = .idle
            } catch {
                state = .error(error.localizedDescription)
            }
        }
    }

    // MARK: - Texto

    func sendText(_ text: String) {
        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        guard backendOnline else {
            state = .error("Backend offline")
            return
        }
        guard canStartInteraction else { return }
        responseTask?.cancel()
        responseTask = Task {
            await respond(to: trimmed, source: .typed)
            responseTask = nil
        }
    }

    /// LLM (`/chat`) + TTS (`/tts`) — compartilhado entre voz e texto.
    private func respond(to userText: String, source: MessageSource) async {
        appendMessage(role: "user", content: userText, source: source)
        state = .thinking
        do {
            try Task.checkCancellation()
            let result = try await client.chat(
                messages: history,
                maxTokens: settings.maxTokens,
                temperature: settings.temperature
            )
            let answer = result.content.isEmpty ? (result.reasoning ?? "") : result.content
            appendMessage(role: "assistant", content: answer, source: .assistant)
            if settings.speakResponses {
                state = .synthesizing
                let stream = client.ttsStream(
                    text: answer,
                    speed: settings.ttsSpeed,
                    voice: settings.ttsVoice.isEmpty ? nil : settings.ttsVoice
                )
                try Task.checkCancellation()
                try await audioPlayer.play(stream: stream) {
                    state = .speaking
                }
            }
            if state != .idle { state = .idle }
        } catch is CancellationError {
            state = .idle
        } catch {
            state = .error(error.localizedDescription)
        }
    }

    func clearConversation() {
        messages = []
        history = []
        audioPlayer.stop()
        historyStore.startNewConversation()
        state = .idle
    }

    /// Carrega uma conversa salva e a torna ativa: próximas trocas continuam nela.
    func resumeConversation(_ conversation: ConversationRecord) {
        responseTask?.cancel()
        responseTask = nil
        audioPlayer.stop()
        let loaded = historyStore.messages(for: conversation).map { record in
            ChatMessage(
                id: record.id,
                role: record.role,
                content: record.text,
                timestamp: record.timestamp,
                source: MessageSource(rawValue: record.source) ?? .typed
            )
        }
        messages = loaded
        history = ConversationHistory.trimmed(loaded)
        historyStore.resume(conversation)
        state = .idle
    }

    private func appendMessage(role: String, content: String, source: MessageSource) {
        let msg = ChatMessage(role: role, content: content, source: source)
        messages.append(msg)
        history.append(msg)
        history = ConversationHistory.trimmed(history)
        historyStore.append(role: role, text: content, source: source)
    }

    func refreshBackendStatus() {
        Task {
            await backendManager.checkNow()
        }
    }
}
