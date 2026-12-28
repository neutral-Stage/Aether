import SwiftUI

/// How a state looks. No position: that is `CompanionLayout`'s.
struct CompanionLook: Equatable {
    /// What moves around the marker.
    enum Halo { case none, pulse, rings }

    let tint: Color
    /// An SF Symbol on the marker, if any.
    let symbol: String?
    let halo: Halo
    /// Nothing is really done: in Dry-run, and for a step that Aether only would take.
    let dashed: Bool
    let opacity: Double

    init(_ display: CompanionDisplay, mode: AgentMode) {
        dashed = display.would || mode == .dryRun
        switch display.state {
        case .idle:
            tint = .pink; symbol = nil; halo = .none; opacity = 0.7
        case .listening:
            tint = .blue; symbol = nil; halo = .rings; opacity = 1
        case .thinking:
            tint = .purple; symbol = nil; halo = .pulse; opacity = 1
        case .working:
            tint = .pink; symbol = nil; halo = .none; opacity = 1
        case .waiting:
            tint = .orange; symbol = "questionmark"; halo = .pulse; opacity = 1
        case .paused:
            tint = .gray; symbol = "pause.fill"; halo = .none; opacity = 0.6
        case .error:
            tint = .red; symbol = "exclamationmark"; halo = .none; opacity = 1
        case .done:
            tint = .green; symbol = "checkmark"; halo = .none; opacity = 1
        }
    }

    /// 0 up to 1, over and over.
    static func phase(at seconds: TimeInterval, period: TimeInterval) -> Double {
        let part = seconds.truncatingRemainder(dividingBy: period) / period
        return part < 0 ? part + 1 : part
    }
}

/// What one screen shows. Points are in that screen, from its top left.
struct CompanionContent: Equatable {
    var tip: CGPoint
    var label: String
    /// The centre of the label.
    var pill: CGPoint
    var look: CompanionLook
    /// How long it takes to get to `tip` from where it was. 0 when it does not fly there.
    var flight: TimeInterval
    /// Changes when it goes to another place without flying: it fades in there.
    var spot: Int
    /// Changes with each arrival at a target. 0 before the first.
    var landing: Int
    /// Reduce Motion is on: nothing moves by itself.
    var still: Bool
}

/// Where things go. Everything is in top-left points, but for the frames of AppKit that `rest`
/// takes.
enum CompanionLayout {
    /// The marker's tip is the middle of its top edge.
    static let marker = CGSize(width: 20, height: 28)
    private static let gap: CGFloat = 5
    private static let margin: CGFloat = 8

    /// The screen that holds `tip`, or the nearest one, and the tip within it.
    static func screen(for tip: CGPoint, frames: [CGRect]) -> (index: Int, local: CGPoint)? {
        func nearest(in frame: CGRect) -> CGPoint {
            CGPoint(x: clamp(tip.x, frame.minX, frame.maxX), y: clamp(tip.y, frame.minY, frame.maxY))
        }
        let closest = frames.indices.min(by: { a, b in
            OverlayGeometry.distance(tip, nearest(in: frames[a]))
                < OverlayGeometry.distance(tip, nearest(in: frames[b]))
        })
        guard let index = OverlayGeometry.screenIndex(for: tip, frames: frames) ?? closest
        else { return nil }
        let point = nearest(in: frames[index])
        return (index: index, local: CGPoint(x: point.x - frames[index].minX,
                                             y: point.y - frames[index].minY))
    }

    /// The rest point: just below the lower left corner of the status panel, or without one at
    /// the top right. `panel` and `visible`, the visible frame of its screen, are AppKit frames.
    static func rest(panel: CGRect?, visible: CGRect, primaryHeight: CGFloat) -> CGPoint {
        var point = CGPoint(x: visible.maxX - 34, y: visible.maxY - 24)
        if let panel {
            point = CGPoint(x: panel.minX + marker.width / 2, y: panel.minY - 4)
        }
        // All of the marker, which hangs down from the point, stays in sight.
        point.x = clamp(point.x, visible.minX + marker.width / 2, visible.maxX - marker.width / 2)
        point.y = clamp(point.y, visible.minY + marker.height, visible.maxY)
        return OverlayGeometry.topLeft(point, primaryHeight: primaryHeight)
    }

    /// The centre of a label of `size`: under the marker, above the tip when there is no room
    /// below, and always inside `visible`.
    static func pill(tip: CGPoint, size: CGSize, visible: CGRect) -> CGPoint {
        var y = tip.y + marker.height + gap + size.height / 2
        if y + size.height / 2 > visible.maxY - margin { y = tip.y - gap - size.height / 2 }
        return CGPoint(
            x: clamp(tip.x, visible.minX + margin + size.width / 2,
                     visible.maxX - margin - size.width / 2),
            y: clamp(y, visible.minY + margin + size.height / 2,
                     visible.maxY - margin - size.height / 2))
    }

    /// What a screen shows after `old`, which is nil when it shows no companion yet.
    static func content(after old: CompanionContent?, tip: CGPoint, atRest: Bool, label: String,
                        pill: CGPoint, look: CompanionLook,
                        reduceMotion: Bool) -> CompanionContent {
        var new = CompanionContent(tip: tip, label: label, pill: pill, look: look, flight: 0,
                                   spot: old?.spot ?? 0, landing: old?.landing ?? 0,
                                   still: reduceMotion)
        if let old, old.tip == tip {
            new.flight = old.flight     // it may still be on its way
            return new
        }
        if reduceMotion {
            new.spot += 1
        } else if let old {
            let distance = OverlayGeometry.distance(old.tip, tip)
            new.flight = CompanionModel.flightDuration(distance: distance)
        }
        if !atRest { new.landing += 1 }
        return new
    }

    private static func clamp(_ value: CGFloat, _ low: CGFloat, _ high: CGFloat) -> CGFloat {
        min(max(value, low), high)
    }
}

/// What the view of one screen draws. Nil: the companion is not on this screen.
@MainActor
final class CompanionScene: ObservableObject {
    @Published var content: CompanionContent?
}

/// The companion on one screen: a teardrop whose tip is the point it shows, and a label.
struct CompanionView: View {
    @ObservedObject var scene: CompanionScene
    let size: CGSize

    var body: some View {
        ZStack(alignment: .topLeading) {
            Color.clear
            if let content = scene.content {
                if content.landing > 0 && !content.still {
                    CompanionRipple(tint: content.look.tint, delay: content.flight)
                        .position(content.tip)
                        .id(content.landing)
                }
                CompanionFigure(content: content)
                    .id(content.spot)
                    .transition(.opacity)
            }
        }
        .frame(width: size.width, height: size.height)
        .ignoresSafeArea()
        .allowsHitTesting(false)
        .accessibilityHidden(true)
    }
}

/// The marker and its label, which fly together.
private struct CompanionFigure: View {
    let content: CompanionContent

    var body: some View {
        ZStack(alignment: .topLeading) {
            Color.clear
            // Across and down ease a little differently, which bends the path.
            CompanionMarker(look: content.look, still: content.still)
                .offset(x: content.tip.x - CompanionLayout.marker.width / 2)
                .animation(.easeInOut(duration: content.flight), value: content.tip)
                .offset(y: content.tip.y)
                .animation(.timingCurve(0.2, 0, 0.4, 1, duration: content.flight),
                           value: content.tip)
            if !content.label.isEmpty {
                CompanionPill(text: content.label)
                    .position(content.pill)
                    .animation(.easeInOut(duration: content.flight), value: content.pill)
                    .transition(.opacity)
            }
        }
    }
}

private struct CompanionMarker: View {
    let look: CompanionLook
    let still: Bool

    var body: some View {
        ZStack {
            if look.halo != .none {
                CompanionHalo(look: look, still: still)
                    .offset(y: 4)
            }
            Teardrop()
                .fill(look.tint.opacity(look.dashed ? 0.4 : 1))
            Teardrop()
                .stroke(Color.white, style: StrokeStyle(lineWidth: 1.5, lineJoin: .round,
                                                        dash: look.dashed ? [3, 2.5] : []))
            if let symbol = look.symbol {
                Image(systemName: symbol)
                    .font(.system(size: 9, weight: .bold))
                    .foregroundStyle(.white)
                    .offset(y: 4)     // the middle of the round part
            }
        }
        .frame(width: CompanionLayout.marker.width, height: CompanionLayout.marker.height)
        .shadow(color: .black.opacity(0.35), radius: 2, x: 0, y: 1)
        .opacity(look.opacity)
    }
}

/// A pulse, or rings that spread. It follows the clock, so no animation is left running.
private struct CompanionHalo: View {
    let look: CompanionLook
    let still: Bool

    var body: some View {
        TimelineView(.animation(minimumInterval: 1.0 / 30.0, paused: still)) { context in
            let now = context.date.timeIntervalSinceReferenceDate
            let phase = still ? 0.4 : CompanionLook.phase(at: now, period: 1.6)
            if look.halo == .pulse {
                pulse(phase)
            } else {
                ZStack {
                    ring(phase)
                    ring(CompanionLook.phase(at: phase + 0.5, period: 1))
                }
            }
        }
    }

    private func pulse(_ phase: Double) -> some View {
        let scale: Double = 0.95 + 0.25 * sin(phase * 2 * Double.pi)
        return Circle()
            .fill(look.tint.opacity(0.35))
            .frame(width: 32, height: 32)
            .scaleEffect(CGFloat(scale))
    }

    private func ring(_ phase: Double) -> some View {
        let scale: Double = 0.8 + 0.9 * phase
        return Circle()
            .stroke(look.tint.opacity(1 - phase), lineWidth: 2)
            .frame(width: 28, height: 28)
            .scaleEffect(CGFloat(scale))
    }
}

/// One ring that spreads where it lands, once it is there.
private struct CompanionRipple: View {
    let tint: Color
    let delay: TimeInterval
    @State private var spread = false

    var body: some View {
        Circle()
            .stroke(tint, lineWidth: 2)
            .frame(width: 44, height: 44)
            .scaleEffect(spread ? 1 : 0.01)
            .opacity(spread ? 0 : 0.9)
            .onAppear {
                withAnimation(.easeOut(duration: 0.5).delay(delay)) { spread = true }
            }
    }
}

private struct CompanionPill: View {
    let text: String

    var body: some View {
        Text(text)
            .font(.system(size: 12, weight: .semibold))
            .foregroundStyle(.white)
            .lineLimit(1)
            .fixedSize()
            .padding(.horizontal, 10)
            .padding(.vertical, 4)
            .background(Color.black.opacity(0.78), in: Capsule())
    }
}

/// A drop with its tip in the middle of the top edge.
private struct Teardrop: Shape {
    func path(in rect: CGRect) -> Path {
        let radius = rect.width / 2
        let center = CGPoint(x: rect.midX, y: rect.maxY - radius)
        let tip = CGPoint(x: rect.midX, y: rect.minY)
        var path = Path()
        path.move(to: tip)
        path.addCurve(to: CGPoint(x: rect.maxX, y: center.y),
                      control1: CGPoint(x: rect.midX + radius * 0.25, y: rect.minY + radius * 0.5),
                      control2: CGPoint(x: rect.maxX, y: center.y - radius * 0.7))
        path.addArc(center: center, radius: radius, startAngle: .degrees(0),
                    endAngle: .degrees(180), clockwise: false)     // through the bottom
        path.addCurve(to: tip,
                      control1: CGPoint(x: rect.minX, y: center.y - radius * 0.7),
                      control2: CGPoint(x: rect.midX - radius * 0.25, y: rect.minY + radius * 0.5))
        path.closeSubpath()
        return path
    }
}
