// 生成 App 图标：从 native/AppIcon-source.png（1024×1024 源图）缩放输出
// iconutil 所需的完整 10 档 native/AppIcon.iconset/。
//
// 用法：swiftc make_icon.swift -o /tmp/make_icon && /tmp/make_icon
// 产物：native/AppIcon.iconset/（再由 iconutil 打成 AppIcon.icns，见 build.sh / package.sh）
//
// 源图：native/AppIcon-source.png（品牌包 macos/wane-dark-hig-1024.png）。
// 本脚本只做等比缩放与 PNG 导出，不重绘 artwork；与 build.sh、package.sh、
// ci.yml、release.yml 的既有流程保持兼容。

import AppKit

let baseDir = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
let sourcePath = baseDir.appendingPathComponent("AppIcon-source.png")
let iconsetDir = baseDir.appendingPathComponent("AppIcon.iconset")

guard let sourceImage = NSImage(contentsOf: sourcePath) else {
    fatalError("无法读取源图: \(sourcePath.path)")
}

let fm = FileManager.default
try? fm.removeItem(at: iconsetDir)
try fm.createDirectory(at: iconsetDir, withIntermediateDirectories: true)

let sizes: [(name: String, pixels: Int)] = [
    ("16x16", 16), ("16x16@2x", 32),
    ("32x32", 32), ("32x32@2x", 64),
    ("128x128", 128), ("128x128@2x", 256),
    ("256x256", 256), ("256x256@2x", 512),
    ("512x512", 512), ("512x512@2x", 1024),
]

let sourceRect = NSRect(x: 0, y: 0,
                        width: sourceImage.size.width,
                        height: sourceImage.size.height)

for entry in sizes {
    let rep = NSBitmapImageRep(
        bitmapDataPlanes: nil, pixelsWide: entry.pixels, pixelsHigh: entry.pixels,
        bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
        colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0)!
    rep.size = NSSize(width: entry.pixels, height: entry.pixels)
    NSGraphicsContext.saveGraphicsState()
    NSGraphicsContext.current = NSGraphicsContext(bitmapImageRep: rep)
    sourceImage.draw(in: NSRect(x: 0, y: 0, width: entry.pixels, height: entry.pixels),
                    from: sourceRect,
                    operation: .copy, fraction: 1.0,
                    respectFlipped: false,
                    hints: [.interpolation: NSImageInterpolation.high.rawValue])
    NSGraphicsContext.restoreGraphicsState()
    let png = rep.representation(using: .png, properties: [:])!
    let out = iconsetDir.appendingPathComponent("icon_\(entry.name).png")
    try png.write(to: out)
    print("  icon_\(entry.name).png")
}

print("iconset 写入完成: \(iconsetDir.path)")