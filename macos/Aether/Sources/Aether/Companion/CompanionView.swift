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

/// Where the panel is and where things are in it. Everything in top-left points.
struct CompanionPlacement: Equatable {
    /// The panel's top left corner, on the screens.
    let origin: CGPoint
    /// The marker's tip, in the panel.
    let tipOffset: CGPoint
    /// The centre of the label, in the panel.
    let pill: CGPoint
}

/// What the panel shows.
struct CompanionContent: Equatable {
    /// The point it shows, in global top-left points.
    var tip: CGPoint
    var placement: CompanionPlacement
    var label: String
    var look: CompanionLook
    /// How long it takes to get to `tip` from where it was. 0 when it does not fly there.
    var flight: TimeInterval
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
    /// Room for the marker, the longest label beside or above it, and what moves around them.
    static let panel = CGSize(width: 320, height: 128)
    /// The largest label. Longer text is cut at the end.
    static let longestPill = CGSize(width: 220, height: 23)
    /// Where the tip is in the panel, away from the edges of the screen.
    private static let tipHome = CGPoint(x: 160, y: 52)
    private static let gap: CGFloat = 5
    private static let margin: CGFloat = 8

    /// The screen that holds `tip` and the tip, or the nearest screen and its nearest point.
    static func screen(for tip: CGPoint, frames: [CGRect]) -> (index: Int, tip: CGPoint)? {
        func nearest(in frame: CGRect) -> CGPoint {
            CGPoint(x: clamp(tip.x, frame.minX, frame.maxX), y: clamp(tip.y, frame.minY, frame.maxY))
        }
        let closest = frames.indices.min(by: { a, b in
            OverlayGeometry.distance(tip, nearest(in: frames[a]))
                < OverlayGeometry.distance(tip, nearest(in: frames[b]))
        })
        guard let index = OverlayGeometry.screenIndex(for: tip, frames: frames) ?? closest
        else { return nil }
        return (index: index, tip: nearest(in: frames[index]))
    }

    /// The panel for a tip and a label of `pillSize`. The panel stays on the screen: near an
    /// edge the tip and the label move inside it instead. Its place depends on the tip alone, so
    /// a new label does not move it.
    static func place(tip: CGPoint, pillSize: CGSize, screen: CGRect,
                      visible: CGRect) -> CompanionPlacement {
        let longest = pill(tip: tip, size: longestPill, visible: visible)
        var x = tip.x - tipHome.x
        x = cover(x, panel.width, from: longest.x - longestPill.width / 2 - 4,
                  to: longest.x + longestPill.width / 2 + 4)
        x = cover(x, panel.width, from: tip.x - marker.width / 2, to: tip.x + marker.width / 2)
        x = clamp(x, screen.minX, screen.maxX - panel.width)
        var y = tip.y - tipHome.y
        y = cover(y, panel.height, from: longest.y - longestPill.height / 2 - 4,
                  to: longest.y + longestPill.height / 2 + 4)
        y = cover(y, panel.height, from: tip.y, to: tip.y + marker.height)
        y = clamp(y, screen.minY, screen.maxY - panel.height)
        // Windows sit on whole points. What is left over goes into the offset of the tip.
        let origin = CGPoint(x: x.rounded(.down), y: y.rounded(.down))
        let label = pill(tip: tip, size: pillSize, visible: visible)
        return CompanionPlacement(
            origin: origin,
            tipOffset: CGPoint(x: tip.x - origin.x, y: tip.y - origin.y),
            pill: CGPoint(x: label.x - origin.x, y: label.y - origin.y))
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

    /// What it shows after `old`, which is nil when nothing shows yet.
    static func content(after old: CompanionContent?, tip: CGPoint, placement: CompanionPlacement,
                        atRest: Bool, label: String, look: CompanionLook,
                        reduceMotion: Bool) -> CompanionContent {
        var new = CompanionContent(tip: tip, placement: placement, label: label, look: look,
                                   flight: 0, landing: old?.landing ?? 0, still: reduceMotion)
        if let old, old.tip == tip {
            new.flight = old.flight     // it may still be on its way
            return new
        }
        if let old, !reduceMotion {
            let distance = OverlayGeometry.distance(old.tip, tip)
            new.flight = CompanionModel.flightDuration(distance: distance)
        }
        if !atRest { new.landing += 1 }
        return new
    }

    /// `start`, moved as little as needed for `length` from there to hold `low` to `high`.
    private static func cover(_ start: CGFloat, _ length: CGFloat, from low: CGFloat,
                              to high: CGFloat) -> CGFloat {
        clamp(start, high - length, low)
    }

    private static func clamp(_ value: CGFloat, _ low: CGFloat, _ high: CGFloat) -> CGFloat {
        min(max(value, low), high)
    }
}

/// What the view draws. The controller changes it as the panel moves.
@MainActor
final class CompanionScene: ObservableObject {
    @Published var content: CompanionContent?
}

/// The companion in its panel: a teardrop whose tip is the point it shows, and a label. The
/// panel does the flying. In here things move only near the edges of the screen, at the same pace.
struct CompanionView: View {
    @ObservedObject var scene: CompanionScene

    var body: some View {
        ZStack(alignment: .topLeading) {
            Color.clear
            if let content = scene.content {
                if content.landing > 0 && !content.still {
                    CompanionRipple(tint: content.look.tint, delay: content.flight)
                        .position(content.placement.tipOffset)
                        .id(content.landing)
                }
                CompanionMarker(look: content.look, still: content.still)
                    .offset(x: content.placement.tipOffset.x - CompanionLayout.marker.width / 2,
                            y: content.placement.tipOffset.y)
                    .animation(.easeInOut(duration: content.flight),
                               value: content.placement.tipOffset)
                if !content.label.isEmpty {
                    CompanionPill(text: content.label)
                        .position(content.placement.pill)
                        .animation(.easeInOut(duration: content.flight),
                                   value: content.placement.pill)
                        .transition(.opacity)
                }
            }
        }
        .frame(width: CompanionLayout.panel.width, height: CompanionLayout.panel.height)
        .ignoresSafeArea()
        .allowsHitTesting(false)
        .accessibilityHidden(true)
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
            .truncationMode(.tail)
            .padding(.horizontal, 10)
            .padding(.vertical, 4)
            .background(Color.black.opacity(0.78), in: Capsule())
            .frame(maxWidth: CompanionLayout.longestPill.width)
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
