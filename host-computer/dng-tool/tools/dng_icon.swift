// Build the local app icon with vector paths, independent of symbol font versions.
import AppKit

func draw() {
    func box(_ x: CGFloat, _ y: CGFloat, _ w: CGFloat, _ h: CGFloat, _ r: CGFloat) -> NSBezierPath {
        NSBezierPath(roundedRect: NSRect(x: x, y: y, width: w, height: h), xRadius: r, yRadius: r)
    }
    func rgb(_ r: CGFloat, _ g: CGFloat, _ b: CGFloat) -> NSColor {
        NSColor(srgbRed: r, green: g, blue: b, alpha: 1)
    }
    let body = box(100, 100, 824, 824, 190)
    NSGradient(starting: rgb(0.13, 0.65, 0.96), ending: rgb(0.02, 0.21, 0.56))!.draw(in: body, angle: -90)
    NSColor.white.withAlphaComponent(0.32).setStroke()
    body.lineWidth = 5
    body.stroke()
    let film = box(226, 233, 572, 558, 47)
    NSGradient(starting: rgb(1, 1, 1), ending: rgb(0.78, 0.93, 1))!.draw(in: film, angle: -90)
    rgb(0.04, 0.32, 0.64).setFill()
    for i in 0..<6 {
        for x in [249, 721] { box(CGFloat(x), CGFloat(271 + i * 86), 54, 51, 10).fill() }
    }
    for y in [264, 529] {
        let frame = box(330, CGFloat(y), 364, 231, 15)
        NSGradient(starting: rgb(0.04, 0.18, 0.38), ending: rgb(0.025, 0.37, 0.67))!.draw(
            in: frame, angle: 90)
    }
    NSColor.white.setFill()
    let mark = NSBezierPath()
    mark.move(to: NSPoint(x: 412, y: 383))
    mark.line(to: NSPoint(x: 483, y: 317))
    mark.line(to: NSPoint(x: 613, y: 446))
    mark.lineWidth = 42
    mark.lineJoinStyle = .round
    mark.lineCapStyle = .round
    NSColor.white.setStroke()
    mark.stroke()
}

let dir = URL(fileURLWithPath: CommandLine.arguments[1])
for size in [16, 32, 128, 256, 512] {
    for scale in [1, 2] {
        let px = size * scale
        let image = NSBitmapImageRep(
            bitmapDataPlanes: nil, pixelsWide: px, pixelsHigh: px, bitsPerSample: 8,
            samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
            bytesPerRow: 0, bitsPerPixel: 0)!
        let context = NSGraphicsContext(bitmapImageRep: image)!
        NSGraphicsContext.saveGraphicsState()
        NSGraphicsContext.current = context
        context.cgContext.scaleBy(x: CGFloat(px) / 1024, y: CGFloat(px) / 1024)
        draw()
        NSGraphicsContext.restoreGraphicsState()
        let name = "icon_\(size)x\(size)" + (scale == 1 ? "" : "@2x") + ".png"
        try image.representation(using: .png, properties: [:])!.write(to: dir.appendingPathComponent(name))
    }
}
