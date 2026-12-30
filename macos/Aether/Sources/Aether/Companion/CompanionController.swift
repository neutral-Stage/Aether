import AppKit
import SwiftUI

/// Puts the companion on the screen: a small marker that shows what Aether does and where.
///
/// It is one small, borderless, click-through panel that moves to where the companion goes, just
/// below the pointer overlay's level, on all Spaces and left out of screen capture. What to show
/// is decided by `CompanionModel`, where it goes by `CompanionLayout`.
@MainActor
final class CompanionController {
    /// What was asked for last, to draw only what is new.
    private struct Drawn: Equatable {
        let display: CompanionDisplay
        let mode: AgentMode
    }

    private var latest: Drawn?
    private var drawn: Drawn?
    /// The screens as they were at the last `render`, in global top-left points.
    private var frames: [CGRect] = []
    private var primaryHeight: CGFloat = 0
    /// Made when first needed.
    private var panel: NSPanel?
    private var scene = CompanionScene()
    /// What the panel shows, or will once it has faded out to go to another place.
    private var content: CompanionContent?
    /// Set while the panel fades out (Reduce Motion).
    private var fadeTask: Task<Void, Never>?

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
        let height = primary.frame.height
        // The same flip turns AppKit frames into top-left ones.
        let now = screens.map { OverlayGeometry.appKitRect($0.frame, primaryHeight: height) }
        if now != frames {
            hide()
            frames = now
            primaryHeight = height
        }
        guard new != drawn, let found = CompanionLayout.screen(for: display.tip, frames: frames)
        else { return }
        drawn = new

        let placement = CompanionLayout.place(
            tip: found.tip, pillSize: Self.pillSize(display.label), screen: frames[found.index],
            visible: OverlayGeometry.appKitRect(screens[found.index].visibleFrame,
                                                primaryHeight: height))
        let old = content
        let next = CompanionLayout.content(
            after: old, tip: found.tip, placement: placement, atRest: display.atRest,
            label: display.label, look: CompanionLook(display, mode: mode),
            reduceMotion: NSWorkspace.shared.accessibilityDisplayShouldReduceMotion)
        content = next
        show(next, after: old)
    }

    /// Takes it off the screen, until the next `render`.
    func hide() {
        fadeTask?.cancel()
        fadeTask = nil
        panel?.orderOut(nil)
        panel = nil
        content = nil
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

    /// The AppKit origin (lower left corner) of a panel that has `tip`, a global top-left point,
    /// at `tipOffset` from its own top left corner.
    nonisolated static func panelOrigin(tip: CGPoint, tipOffset: CGPoint, panelSize: CGSize,
                                        primaryHeight: CGFloat) -> CGPoint {
        let point = OverlayGeometry.appKit(tip, primaryHeight: primaryHeight)
        return CGPoint(x: point.x - tipOffset.x, y: point.y + tipOffset.y - panelSize.height)
    }

    // MARK: - The panel

    private func show(_ next: CompanionContent, after old: CompanionContent?) {
        guard let panel, let old else {
            let made = makePanel(at: frame(for: next))
            self.panel = made
            scene.content = next
            made.orderFrontRegardless()
            return
        }
        if fadeTask != nil { return }     // it shows the latest content when it has moved
        if next.still && next.tip != old.tip {
            fadeAcross()
            return
        }
        // For the same tip the panel's place can change too, when the Dock comes or goes.
        if next.tip != old.tip || next.placement.origin != old.placement.origin {
            move(panel, to: frame(for: next), duration: next.flight)
        }
        withAnimation(.easeInOut(duration: 0.2)) { scene.content = next }
    }

    private func move(_ panel: NSPanel, to frame: CGRect, duration: TimeInterval) {
        NSAnimationContext.runAnimationGroup { context in
            context.duration = duration
            context.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
            panel.animator().setFrame(frame, display: true)
        }
    }

    private func fade(_ panel: NSPanel, to alpha: CGFloat) {
        NSAnimationContext.runAnimationGroup { context in
            context.duration = 0.15
            panel.animator().alphaValue = alpha
        }
    }

    /// Reduce Motion: out here, in there.
    private func fadeAcross() {
        guard let panel else { return }
        fade(panel, to: 0)
        fadeTask = Task { @MainActor [weak self] in
            try? await Task.sleep(nanoseconds: 160_000_000)
            guard let self, !Task.isCancelled else { return }
            self.fadeTask = nil
            guard let panel = self.panel, let content = self.content else { return }
            // Through the animator, which also ends a flight that is still under way.
            self.move(panel, to: self.frame(for: content), duration: 0)
            self.scene.content = content
            self.fade(panel, to: 1)
        }
    }

    private func frame(for content: CompanionContent) -> CGRect {
        CGRect(origin: Self.panelOrigin(tip: content.tip, tipOffset: content.placement.tipOffset,
                                        panelSize: CompanionLayout.panel,
                                        primaryHeight: primaryHeight),
               size: CompanionLayout.panel)
    }

    /// The size of `CompanionPill` with this text.
    private static func pillSize(_ text: String) -> CGSize {
        let font = NSFont.systemFont(ofSize: 12, weight: .semibold)
        let width = (text as NSString).size(withAttributes: [.font: font]).width + 20
        return CGSize(width: min(width, CompanionLayout.longestPill.width),
                      height: CompanionLayout.longestPill.height)
    }

    private func makePanel(at frame: CGRect) -> NSPanel {
        // Borderless, so it never becomes the key or main window.
        let panel = NSPanel(contentRect: frame, styleMask: [.borderless, .nonactivatingPanel],
                            backing: .buffered, defer: false)
        panel.setFrame(frame, display: false)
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
        self.scene = scene
        let view = NSView(frame: NSRect(origin: .zero, size: frame.size))
        let host = NSHostingView(rootView: CompanionView(scene: scene))
        host.frame = view.bounds
        host.autoresizingMask = [.width, .height]
        view.addSubview(host)     // not the content view itself, which would size the panel
        panel.contentView = view
        return panel
    }
}
