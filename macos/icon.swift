import AppKit

let size = NSSize(width: 1024, height: 1024)
let image = NSImage(size: size)
image.lockFocus()
NSColor(srgbRed: 0.14, green: 0.32, blue: 0.77, alpha: 1).setFill()
NSBezierPath(roundedRect: NSRect(x: 45, y: 45, width: 934, height: 934), xRadius: 205, yRadius: 205).fill()
let color = NSImage.SymbolConfiguration(paletteColors: [.white])
let symbol = NSImage(systemSymbolName: "book.closed.fill", accessibilityDescription: nil)?
    .withSymbolConfiguration(color)
if let symbol = symbol {
    symbol.draw(in: NSRect(x: 285, y: 250, width: 454, height: 524))
}
image.unlockFocus()
if let data = image.tiffRepresentation,
   let png = NSBitmapImageRep(data: data)?.representation(using: .png, properties: [:]) {
    try png.write(to: URL(fileURLWithPath: CommandLine.arguments[1]))
} else {
    exit(1)
}
