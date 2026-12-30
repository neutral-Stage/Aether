import AppKit
import SwiftUI

/// Shown before Live starts for the first time, and again when the services it uses
/// change: what is sent, and to whom.
struct LiveConsentView: View {
    let disclosure: LiveDisclosure
    /// true: start Live.
    let onAnswer: (Bool) -> Void

    var body: some View {
        VStack(alignment: .leading, spacing: 12) {
            Label("Start Live?", systemImage: "waveform.circle.fill")
                .font(.headline)
                .foregroundStyle(.blue)
            Text("While Live is on, the microphone stays open and Aether can look at your "
                 + "screen. This is what goes where:")
                .font(.body)
                .fixedSize(horizontal: false, vertical: true)
            ForEach(disclosure.destinations.indices, id: \.self) { index in
                let destination = disclosure.destinations[index]
                VStack(alignment: .leading, spacing: 2) {
                    Text(destination.local ? "This Mac" : destination.name)
                        .font(.callout.weight(.semibold))
                    Text(LiveDisclosure.describe(destination.gets))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
            Text("Tasks you ask for use the same models as your other runs. End Live from the "
                 + "menu bar, with ⌃⌥L, or by saying “that's all”.")
                .font(.caption)
                .foregroundStyle(.secondary)
                .fixedSize(horizontal: false, vertical: true)
            HStack {
                Button("Not now", role: .cancel) { onAnswer(false) }
                    .keyboardShortcut(.cancelAction)
                Spacer()
                // No Return shortcut: "Hey Aether" can bring this up while the user types.
                Button("Start Live") { onAnswer(true) }
            }
        }
        .padding(18)
        .frame(width: 380)
        .background(.ultraThickMaterial)
        .clipShape(RoundedRectangle(cornerRadius: 14, style: .continuous))
        .overlay(
            RoundedRectangle(cornerRadius: 14, style: .continuous)
                .strokeBorder(.blue.opacity(0.35), lineWidth: 1)
        )
    }
}

@MainActor
final class LiveConsentPanel: NSObject {
    private var panel: NSPanel?
    var isShowing: Bool { panel != nil }

    func show(_ disclosure: LiveDisclosure, onAnswer: @escaping (Bool) -> Void) {
        hide()
        let view = LiveConsentView(disclosure: disclosure, onAnswer: { [weak self] accepted in
            self?.hide()
            onAnswer(accepted)
        })
        let host = NSHostingView(rootView: view)
        let p = NSPanel(
            contentRect: NSRect(origin: .zero, size: host.fittingSize),
            styleMask: [.nonactivatingPanel, .hudWindow],
            backing: .buffered,
            defer: false
        )
        p.isFloatingPanel = true
        p.level = .floating + 1
        p.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary]
        p.title = "Aether Live"
        p.contentView = host
        p.backgroundColor = .clear
        p.isOpaque = false
        if let screen = NSScreen.main?.visibleFrame {
            let size = p.frame.size
            p.setFrameOrigin(NSPoint(x: screen.midX - size.width / 2,
                                     y: screen.midY - size.height / 2))
        }
        panel = p
        p.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    func hide() {
        panel?.orderOut(nil)
        panel = nil
    }
}
