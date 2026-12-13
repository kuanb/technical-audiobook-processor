import AppKit

let arguments = CommandLine.arguments
guard arguments.count == 3, let mark = NSImage(contentsOfFile: arguments[1]) else {
    fputs("Usage: draw-icon <mark.png> <icon.png>\n", stderr)
    exit(1)
}

let size = NSSize(width: 1024, height: 1024)
let image = NSImage(size: size)
image.lockFocus()
NSColor(srgbRed: 0.14, green: 0.32, blue: 0.77, alpha: 1).setFill()
NSBezierPath(roundedRect: NSRect(x: 45, y: 45, width: 934, height: 934), xRadius: 205, yRadius: 205).fill()
mark.draw(in: NSRect(x: 142, y: 142, width: 740, height: 740))
image.unlockFocus()
if let data = image.tiffRepresentation,
   let png = NSBitmapImageRep(data: data)?.representation(using: .png, properties: [:]) {
    try png.write(to: URL(fileURLWithPath: arguments[2]))
} else {
    exit(1)
}
