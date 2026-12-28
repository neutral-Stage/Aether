import SwiftUI

/// The mode switch in the menu bar menu, and whether the companion shows.
struct ModeMenu: View {
    /// The mode in effect.
    let mode: AgentMode
    @ObservedObject var client: OrchestratorClient
    @Binding var showsCompanion: Bool
    /// Changes the mode. Returns when that is done or has failed.
    let choose: (AgentMode) async -> Void

    /// What the user picked, until the mode is changed. Nil again when that fails, which puts
    /// the control back on the mode in effect.
    @State private var picked: AgentMode?

    private var selected: AgentMode { picked ?? mode }

    /// A task keeps the mode it started with. Switching to one that never acts stops it.
    nonisolated static func appliesLater(isRunning: Bool, selected: AgentMode) -> Bool {
        isRunning && selected.acts
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 4) {
            Picker("Mode", selection: Binding(get: { selected }, set: { pick($0) })) {
                ForEach(AgentMode.allCases, id: \.self) { mode in
                    Text(mode.label).tag(mode)
                }
            }
            .pickerStyle(.segmented)
            .labelsHidden()
            Text(selected.blurb)
                .font(.caption2)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            if Self.appliesLater(isRunning: client.isRunning, selected: selected) {
                Text("Applies to the next task")
                    .font(.caption2)
                    .foregroundStyle(.orange)
            }
            Toggle("Show companion", isOn: $showsCompanion)
                .toggleStyle(.checkbox)
        }
        .frame(width: 300, alignment: .leading)
    }

    private func pick(_ new: AgentMode) {
        guard new != selected else { return }
        picked = new
        Task {
            await choose(new)
            if picked == new { picked = nil }     // unless the user has picked another by now
        }
    }
}
