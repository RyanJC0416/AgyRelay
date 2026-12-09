import AppKit
import SwiftUI

struct ConversationItem: Identifiable, Decodable, Hashable {
    let conversation_id: String
    let title: String
    let workspaces: [String]
    let workspace_label: String
    let project_name: String
    let step_count: Int
    let status: String
    let last_modified_time: String
    let has_transcript: Bool
    let artifact_count: Int

    var id: String { conversation_id }

    var shortTime: String {
        // Parse "YYYY-MM-DD HH:MM:SS(.ffffff)+00:00"
        let trimmed = String(last_modified_time.prefix(19))
        let df = DateFormatter()
        df.dateFormat = "yyyy-MM-dd HH:mm:ss"
        df.timeZone = TimeZone(secondsFromGMT: 0)
        guard let date = df.date(from: trimmed) else { return String(last_modified_time.prefix(16)) }
        let diff = Int(Date().timeIntervalSince(date))
        if diff < 60 { return "刚刚" }
        if diff < 3600 { return "\(diff / 60)分钟前" }
        if diff < 86400 { return "\(diff / 3600)小时前" }
        return "\(diff / 86400)天前"
    }
}

struct PackResult: Decodable {
    let conversation_id: String
    let title: String
    let workspaces: [String]
    let handoff_path: String
    let latest_path: String
    let return_path: String
    let chars: Int
    let prompt: String
}

struct RelayConfig: Decodable {
    var extra_memory_paths: [String]
    var default_turns: Int
    var max_chars: Int
    var prompt_mode: String
}

private func summarizeError(_ raw: String) -> String {
    let lines = raw.split(whereSeparator: \.isNewline).map { $0.trimmingCharacters(in: .whitespaces) }.filter { !$0.isEmpty }
    return String((lines.last ?? raw).prefix(140))
}

private func runCoreSync(scriptPath: String, args: [String]) -> (Int32, String, String) {
    let proc = Process()
    proc.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
    proc.arguments = [scriptPath] + args
    proc.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
    var env = ProcessInfo.processInfo.environment
    env["LANG"] = env["LANG"] ?? "en_US.UTF-8"
    env["LC_ALL"] = env["LC_ALL"] ?? "en_US.UTF-8"
    env["PYTHONUTF8"] = "1"
    env["TMPDIR"] = env["TMPDIR"] ?? NSTemporaryDirectory()
    proc.environment = env
    let outPipe = Pipe()
    let errPipe = Pipe()
    proc.standardOutput = outPipe
    proc.standardError = errPipe
    do {
        try proc.run()
        let outData = outPipe.fileHandleForReading.readDataToEndOfFile()
        let errData = errPipe.fileHandleForReading.readDataToEndOfFile()
        proc.waitUntilExit()
        return (
            proc.terminationStatus,
            String(data: outData, encoding: .utf8) ?? "",
            String(data: errData, encoding: .utf8) ?? ""
        )
    } catch {
        return (-1, "", error.localizedDescription)
    }
}

@MainActor
final class RelayStore: ObservableObject {
    @Published var conversations: [ConversationItem] = []
    @Published var selectedId: String? = nil
    @Published var searchText: String = ""
    @Published var isLoading: Bool = false
    @Published var statusMessage: String = ""
    @Published var isError: Bool = false
    @Published var lastHandoffPath: String = ""
    @Published var promptMode: String = "file"
    @Published var extraMemoryPaths: [String] = []
    @Published var showSettings: Bool = false

    let scriptPath: String
    let mcpCommand: String = "\(NSHomeDirectory())/.local/bin/agy-relay --mcp"

    init() {
        if let bundled = Bundle.main.path(forResource: "agy_relay_core", ofType: "py") {
            self.scriptPath = bundled
        } else {
            self.scriptPath = "\(NSHomeDirectory())/.local/bin/agy-relay"
        }
        loadConfig()
        refresh()
    }

    var filteredConversations: [ConversationItem] {
        let q = searchText.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        if q.isEmpty { return conversations }
        return conversations.filter {
            $0.title.lowercased().contains(q)
                || $0.workspace_label.lowercased().contains(q)
                || $0.workspaces.joined(separator: " ").lowercased().contains(q)
        }
    }

    var selectedConversation: ConversationItem? {
        guard let sid = selectedId else { return filteredConversations.first }
        return conversations.first(where: { $0.conversation_id == sid }) ?? filteredConversations.first
    }

    func loadConfig() {
        let script = self.scriptPath
        Task.detached {
            let (code, out, _) = runCoreSync(scriptPath: script, args: ["config"])
            guard code == 0, let data = out.data(using: .utf8),
                  let cfg = try? JSONDecoder().decode(RelayConfig.self, from: data) else { return }
            await MainActor.run {
                self.promptMode = cfg.prompt_mode
                self.extraMemoryPaths = cfg.extra_memory_paths
            }
        }
    }

    func setPromptMode(_ mode: String) {
        promptMode = mode
        let script = self.scriptPath
        Task.detached {
            _ = runCoreSync(scriptPath: script, args: ["config", "--mode", mode])
        }
    }

    func addMemoryPath() {
        let panel = NSOpenPanel()
        panel.canChooseFiles = true
        panel.canChooseDirectories = true
        panel.allowsMultipleSelection = false
        panel.prompt = "添加为 Memory 来源"
        NSApp.activate(ignoringOtherApps: true)
        if panel.runModal() == .OK, let url = panel.url {
            let path = url.path
            let script = self.scriptPath
            Task.detached {
                let (code, out, _) = runCoreSync(scriptPath: script, args: ["config", "--add-memory", path])
                guard code == 0, let data = out.data(using: .utf8),
                      let cfg = try? JSONDecoder().decode(RelayConfig.self, from: data) else { return }
                await MainActor.run {
                    self.extraMemoryPaths = cfg.extra_memory_paths
                    self.showBanner("已添加记忆来源：\(url.lastPathComponent)", error: false)
                }
            }
        }
    }

    func removeMemoryPath(_ path: String) {
        let script = self.scriptPath
        Task.detached {
            let (code, out, _) = runCoreSync(scriptPath: script, args: ["config", "--remove-memory", path])
            guard code == 0, let data = out.data(using: .utf8),
                  let cfg = try? JSONDecoder().decode(RelayConfig.self, from: data) else { return }
            await MainActor.run {
                self.extraMemoryPaths = cfg.extra_memory_paths
            }
        }
    }

    func refresh() {
        isLoading = true
        let script = self.scriptPath
        Task.detached {
            let (code, out, err) = runCoreSync(scriptPath: script, args: ["list", "--limit", "25", "--json"])
            await MainActor.run {
                self.isLoading = false
                if code == 0, let data = out.data(using: .utf8),
                   let items = try? JSONDecoder().decode([ConversationItem].self, from: data) {
                    self.conversations = items
                    if self.selectedId == nil || !items.contains(where: { $0.conversation_id == self.selectedId }) {
                        self.selectedId = items.first?.conversation_id
                    }
                } else {
                    self.showBanner("读取 Antigravity 对话失败：\(summarizeError(err))", error: true)
                }
            }
        }
    }

    func relayToAgent(openGemini: Bool) {
        guard let item = selectedConversation else { return }
        isLoading = true
        let script = self.scriptPath
        let cid = item.conversation_id
        let mode = self.promptMode
        Task.detached {
            let (code, out, err) = runCoreSync(
                scriptPath: script,
                args: ["pack", cid, "--mode", mode, "--json"]
            )
            await MainActor.run {
                self.isLoading = false
                guard code == 0, let data = out.data(using: .utf8),
                      let res = try? JSONDecoder().decode(PackResult.self, from: data) else {
                    self.showBanner("打包失败：\(summarizeError(err))", error: true)
                    return
                }
                self.lastHandoffPath = res.handoff_path
                self.copyToClipboard(res.prompt)
                if openGemini {
                    let geminiURL = URL(fileURLWithPath: "/Applications/Gemini.app")
                    if FileManager.default.fileExists(atPath: geminiURL.path) {
                        let conf = NSWorkspace.OpenConfiguration()
                        conf.activates = true
                        NSWorkspace.shared.openApplication(at: geminiURL, configuration: conf, completionHandler: nil)
                        self.showBanner("已打包(\(res.chars)字)并复制指令 → 切到 Gemini.app 按 ⌘V 回车", error: false)
                    } else {
                        self.showBanner("已复制指令，但未找到 /Applications/Gemini.app", error: true)
                    }
                } else {
                    self.showBanner("已打包(\(res.chars)字)并复制指令 → 粘贴到任意 Agent 按回车", error: false)
                }
            }
        }
    }

    func copyReturnPrompt() {
        guard let item = selectedConversation else { return }
        let script = self.scriptPath
        let cid = item.conversation_id
        Task.detached {
            let (code, out, err) = runCoreSync(scriptPath: script, args: ["return-prompt", cid])
            await MainActor.run {
                if code == 0 {
                    self.copyToClipboard(out.trimmingCharacters(in: .whitespacesAndNewlines))
                    self.showBanner("已复制回流指令，切回 Antigravity 粘贴即可接回进展", error: false)
                } else {
                    self.showBanner("生成回流指令失败：\(summarizeError(err))", error: true)
                }
            }
        }
    }

    func openLatestHandoffFile() {
        let path = lastHandoffPath.isEmpty ? "\(NSHomeDirectory())/.gemini/handoff/latest.md" : lastHandoffPath
        if FileManager.default.fileExists(atPath: path) {
            NSWorkspace.shared.open(URL(fileURLWithPath: path))
        } else {
            showBanner("尚未生成交接包，请先点击一次接力", error: true)
        }
    }

    func copyToClipboard(_ text: String) {
        let pb = NSPasteboard.general
        pb.clearContents()
        pb.setString(text, forType: .string)
    }

    func showBanner(_ msg: String, error: Bool) {
        statusMessage = msg
        isError = error
    }
}

struct RelayPopoverView: View {
    @ObservedObject var store: RelayStore

    var body: some View {
        VStack(spacing: 0) {
            // Header
            HStack(spacing: 8) {
                Image(systemName: "arrow.triangle.2.circlepath.circle.fill")
                    .font(.title3)
                    .foregroundStyle(.blue)
                VStack(alignment: .leading, spacing: 1) {
                    Text("AgyRelay")
                        .font(.headline)
                    Text("Antigravity → 其他 Agent 无缝接力")
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                Button {
                    store.refresh()
                } label: {
                    Image(systemName: "arrow.clockwise")
                }
                .buttonStyle(.borderless)
                .help("刷新 Antigravity 对话列表")

                Button {
                    withAnimation(.easeInOut(duration: 0.15)) {
                        store.showSettings.toggle()
                    }
                } label: {
                    Image(systemName: store.showSettings ? "gearshape.fill" : "gearshape")
                }
                .buttonStyle(.borderless)
                .help("Memory 来源与 MCP 设置")
            }
            .padding(.horizontal, 12)
            .padding(.vertical, 10)

            Divider()

            if store.showSettings {
                settingsSection
                Divider()
            }

            // Search bar
            HStack(spacing: 6) {
                Image(systemName: "magnifyingglass")
                    .foregroundStyle(.secondary)
                    .font(.caption)
                TextField("搜索对话标题或工作区...", text: $store.searchText)
                    .textFieldStyle(.plain)
                    .font(.callout)
                if !store.searchText.isEmpty {
                    Button {
                        store.searchText = ""
                    } label: {
                        Image(systemName: "xmark.circle.fill")
                            .foregroundStyle(.secondary)
                    }
                    .buttonStyle(.borderless)
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(Color.primary.opacity(0.05))
            .cornerRadius(7)
            .padding(.horizontal, 12)
            .padding(.vertical, 8)

            // Conversations list
            ScrollView {
                LazyVStack(spacing: 4) {
                    ForEach(store.filteredConversations) { item in
                        ConversationRow(
                            item: item,
                            isSelected: store.selectedConversation?.conversation_id == item.conversation_id
                        )
                        .contentShape(Rectangle())
                        .onTapGesture {
                            store.selectedId = item.conversation_id
                        }
                    }
                }
                .padding(.horizontal, 10)
                .padding(.bottom, 8)
            }
            .frame(height: 290)

            if !store.statusMessage.isEmpty {
                HStack(spacing: 6) {
                    Image(systemName: store.isError ? "exclamationmark.triangle.fill" : "checkmark.circle.fill")
                        .foregroundStyle(store.isError ? .red : .green)
                        .font(.caption)
                    Text(store.statusMessage)
                        .font(.caption)
                        .lineLimit(2)
                    Spacer()
                }
                .padding(.horizontal, 12)
                .padding(.vertical, 6)
                .background((store.isError ? Color.red : Color.green).opacity(0.1))
            }

            Divider()

            // Action footer
            VStack(spacing: 8) {
                HStack(spacing: 8) {
                    Picker("", selection: Binding(
                        get: { store.promptMode },
                        set: { store.setPromptMode($0) }
                    )) {
                        Text("文件交接（免配）").tag("file")
                        Text("MCP 接力").tag("mcp")
                    }
                    .pickerStyle(.segmented)
                    .labelsHidden()
                    .controlSize(.small)
                }

                HStack(spacing: 8) {
                    Button {
                        store.relayToAgent(openGemini: false)
                    } label: {
                        HStack(spacing: 5) {
                            Image(systemName: "doc.on.doc.fill")
                            Text("复制至其他 Agent")
                                .fontWeight(.semibold)
                        }
                        .frame(maxWidth: .infinity)
                    }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.large)
                    .disabled(store.selectedConversation == nil || store.isLoading)

                    Button {
                        store.relayToAgent(openGemini: true)
                    } label: {
                        Image(systemName: "sparkles")
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.large)
                    .help("打包、复制并直接唤起 Gemini.app")
                    .disabled(store.selectedConversation == nil || store.isLoading)
                }

                HStack(spacing: 8) {
                    Button {
                        store.openLatestHandoffFile()
                    } label: {
                        Label("查看交接包", systemImage: "doc.text")
                            .font(.caption)
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)

                    Button {
                        store.copyReturnPrompt()
                    } label: {
                        Label("复制回流指令", systemImage: "arrow.uturn.backward")
                            .font(.caption)
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .disabled(store.selectedConversation == nil)

                    Spacer()

                    Button("退出") {
                        NSApplication.shared.terminate(nil)
                    }
                    .buttonStyle(.borderless)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                }
            }
            .padding(12)
        }
        .frame(width: 420)
        .onAppear {
            store.refresh()
        }
    }

    private var settingsSection: some View {
        VStack(alignment: .leading, spacing: 8) {
            HStack {
                Text("额外 Memory 来源（如 Obsidian / 笔记目录）")
                    .font(.caption)
                    .fontWeight(.semibold)
                Spacer()
                Button {
                    store.addMemoryPath()
                } label: {
                    Label("添加", systemImage: "plus")
                        .font(.caption2)
                }
                .buttonStyle(.bordered)
                .controlSize(.mini)
            }

            if store.extraMemoryPaths.isEmpty {
                Text("默认已自动收集工作区 GEMINI.md/AGENTS.md 与插件规则。")
                    .font(.caption2)
                    .foregroundStyle(.secondary)
            } else {
                ForEach(store.extraMemoryPaths, id: \.self) { p in
                    HStack {
                        Text(p)
                            .font(.caption2)
                            .lineLimit(1)
                            .truncationMode(.middle)
                        Spacer()
                        Button {
                            store.removeMemoryPath(p)
                        } label: {
                            Image(systemName: "trash")
                                .font(.caption2)
                                .foregroundStyle(.red)
                        }
                        .buttonStyle(.borderless)
                    }
                }
            }

            Divider()

            VStack(alignment: .leading, spacing: 4) {
                Text("通用本地 MCP 命令（Gemini.app / OpenCode / 其他 Agent）")
                    .font(.caption)
                    .fontWeight(.semibold)
                HStack(spacing: 6) {
                    Text(store.mcpCommand)
                        .font(.system(.caption2, design: .monospaced))
                        .lineLimit(1)
                        .truncationMode(.middle)
                        .padding(.horizontal, 6)
                        .padding(.vertical, 4)
                        .background(Color.primary.opacity(0.06))
                        .cornerRadius(4)
                    Button("复制") {
                        store.copyToClipboard(store.mcpCommand)
                        store.showBanner("已复制 MCP 命令，可配入 Gemini.app / OpenCode 等 Agent", error: false)
                    }
                    .buttonStyle(.bordered)
                    .controlSize(.mini)
                }
            }
        }
        .padding(12)
        .background(Color.primary.opacity(0.03))
    }
}

struct ConversationRow: View {
    let item: ConversationItem
    let isSelected: Bool

    var body: some View {
        HStack(alignment: .top, spacing: 8) {
            Circle()
                .fill(isSelected ? Color.blue : (item.has_transcript ? Color.green.opacity(0.7) : Color.gray.opacity(0.4)))
                .frame(width: 7, height: 7)
                .padding(.top, 5)

            VStack(alignment: .leading, spacing: 3) {
                HStack {
                    Text(item.title)
                        .font(.callout)
                        .fontWeight(isSelected ? .semibold : .regular)
                        .lineLimit(1)
                    Spacer()
                    Text(item.shortTime)
                        .font(.caption2)
                        .foregroundStyle(.secondary)
                }

                HStack(spacing: 6) {
                    Text(item.workspace_label)
                        .font(.caption2)
                        .padding(.horizontal, 5)
                        .padding(.vertical, 1)
                        .background(Color.blue.opacity(0.12))
                        .foregroundStyle(.blue)
                        .cornerRadius(4)

                    Text("\(item.step_count) 步")
                        .font(.caption2)
                        .foregroundStyle(.secondary)

                    if item.artifact_count > 0 {
                        Text("\(item.artifact_count) 产物")
                            .font(.caption2)
                            .foregroundStyle(.orange)
                    }
                    Spacer()
                    Text(String(item.conversation_id.prefix(8)))
                        .font(.system(.caption2, design: .monospaced))
                        .foregroundStyle(.tertiary)
                }
            }
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 6)
        .background(isSelected ? Color.blue.opacity(0.12) : Color.clear)
        .cornerRadius(7)
    }
}

@main
struct AgyRelayApp: App {
    @StateObject private var store = RelayStore()

    var body: some Scene {
        MenuBarExtra("AgyRelay", systemImage: "arrow.triangle.2.circlepath.circle.fill") {
            RelayPopoverView(store: store)
        }
        .menuBarExtraStyle(.window)
    }
}
