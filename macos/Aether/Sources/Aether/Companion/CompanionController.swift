import AppKit
import SwiftUI

/// Puts the companion on the screen: a small marker that shows what Aether does and where.
///
/// One borderless, click-through panel per screen, just below the pointer overlay's level, on
/// all Spaces and left out of screen capture. What to show is decided by `CompanionModel`,
/// where it goes by `CompanionLayout`.
@MainActor
final class CompanionController {
    private struct Stage {
        let panel: NSPanel
        let scene: CompanionScene
    }

    /// What was drawn last, to draw only what is new.
    private struct Drawn: Equatable {
        let display: CompanionDisplay
        let mode: AgentMode
    }

    private var latest: Drawn?
    private var drawn: Drawn?
    /// By the index of the screen. Made when the companion first goes there.
    private var stages: [Int: Stage] = [:]
    /// The screens that `stages` are for, in global top-left points.
    private var frames: [CGRect] = []
    /// The screen it is on.
    private var current: Int?

    init() {}

    /// Whether the user wants to see it. Kept over launches.
    var isVisible: Bool {
        get { AetherConfig.companionVisible }
        set {
            AetherConfig.companionVisible = newValue
            if !newValue {
                hide()
            } else if let latest {
                render(latest.display, mode: latest.mode)
            }
        }
    }

    /// Shows `display`. Cheap when nothing changed.
    func render(_ display: CompanionDisplay, mode: AgentMode) {
        let new = Drawn(display: display, mode: mode)
        latest = new
        let screens = NSScreen.screens
        guard isVisible, let primary = screens.first else { return }
        let primaryHeight = primary.frame.height
        // The same flip turns AppKit frames into top-left ones.
        let now = screens.map { OverlayGeometry.appKitRect($0.frame, primaryHeight: primaryHeight) }
        if now != frames {
            hide()
            frames = now
        }
        guard new != drawn, let place = CompanionLayout.screen(for: display.tip, frames: frames)
        else { return }
        drawn = new

        let visible = OverlayGeometry
            .appKitRect(screens[place.index].visibleFrame, primaryHeight: primaryHeight)
            .offsetBy(dx: -frames[place.index].minX, dy: -frames[place.index].minY)
        let stage = stages[place.index] ?? makeStage(for: screens[place.index], at: place.index)
        let content = CompanionLayout.content(
            after: stage.scene.content, tip: place.local, atRest: display.atRest,
            label: display.label,
            pill: CompanionLayout.pill(tip: place.local, size: Self.pillSize(display.label),
                                       visible: visible),
            look: CompanionLook(display, mode: mode),
            reduceMotion: NSWorkspace.shared.accessibilityDisplayShouldReduceMotion)
        if let current, current != place.index, let left = stages[current] {
            withAnimation(.easeInOut(duration: 0.2)) { left.scene.content = nil }
        }
        current = place.index
        withAnimation(.easeInOut(duration: 0.2)) { stage.scene.content = content }
    }

    /// Takes it off the screen, until the next `render`.
    func hide() {
        for stage in stages.values { stage.panel.orderOut(nil) }
        stages.removeAll()
        current = nil
        drawn = nil
    }

    /// Where it rests, in global top-left points. `panel` is the status panel's frame (AppKit).
    func restPoint(beside panel: CGRect?) -> CGPoint? {
        let screens = NSScreen.screens
        guard let primary = screens.first else { return nil }
        var screen = primary
        if let panel {
            let middle = CGPoint(x: panel.midX, y: panel.midY)
            screen = screens.first { $0.frame.contains(middle) } ?? primary
        }
        return CompanionLayout.rest(panel: panel, visible: screen.visibleFrame,
                                    primaryHeight: primary.frame.height)
    }

    /// The size of `CompanionPill` with this text.
    private static func pillSize(_ text: String) -> CGSize {
        let font = NSFont.systemFont(ofSize: 12, weight: .semibold)
        let size = (text as NSString).size(withAttributes: [.font: font])
        return CGSize(width: size.width + 20, height: size.height + 8)
    }

    private func makeStage(for screen: NSScreen, at index: Int) -> Stage {
        let panel = NSPanel(contentRect: screen.frame, styleMask: [.borderless, .nonactivatingPanel],
                            backing: .buffered, defer: false)
        panel.setFrame(screen.frame, display: false)
        panel.level = NSWindow.Level(rawValue: NSWindow.Level.screenSaver.rawValue - 1)
        panel.isOpaque = false
        panel.backgroundColor = .clear
        panel.hasShadow = false
        panel.ignoresMouseEvents = true
        panel.hidesOnDeactivate = false     // Aether is hardly ever the active app
        panel.collectionBehavior = [.canJoinAllSpaces, .fullScreenAuxiliary, .stationary,
                                    .ignoresCycle]
        panel.sharingType = .none
        let scene = CompanionScene()
        let view = NSView(frame: NSRect(origin: .zero, size: screen.frame.size))
        let host = NSHostingView(rootView: CompanionView(scene: scene, size: screen.frame.size))
        host.frame = view.bounds
        host.autoresizingMask = [.width, .height]
        view.addSubview(host)     // not the content view itself, which would size the panel
        panel.contentView = view
        panel.orderFrontRegardless()
        let stage = Stage(panel: panel, scene: scene)
        stages[index] = stage
        return stage
    }
}
