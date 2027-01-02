// 不编进 App。本机：
// swiftc -parse-as-library -o /tmp/menu-detail-layout-test \
//   native/MenuDetailLayout.swift native/MenuDetailLayoutSelfTest.swift \
//   && /tmp/menu-detail-layout-test

import AppKit
import Foundation

private struct MenuDetailLayoutTestFailure: Error, CustomStringConvertible {
    let description: String
}

private func luminance(_ color: MenuRGB) -> Double {
    func channel(_ value: Double) -> Double {
        if value <= 0.04045 { return value / 12.92 }
        return pow((value + 0.055) / 1.055, 2.4)
    }
    return 0.2126 * channel(color.red) + 0.7152 * channel(color.green) + 0.0722 * channel(color.blue)
}

private func contrast(_ color: MenuRGB, _ background: MenuRGB) -> Double {
    let left = luminance(color)
    let right = luminance(background)
    let lighter = max(left, right)
    let darker = min(left, right)
    return (lighter + 0.05) / (darker + 0.05)
}

private func expect(_ condition: Bool, _ message: String) throws {
    if !condition {
        throw MenuDetailLayoutTestFailure(description: message)
    }
}

private func requireTone(_ tone: String, dark: Bool) throws -> MenuRGB {
    guard let color = MenuDetailLayout.textColor(tone: tone, dark: dark) else {
        throw MenuDetailLayoutTestFailure(description: "缺少 \(tone) \(dark ? "深色" : "亮色")")
    }
    return color
}

private func expectHierarchy(dark: Bool) throws {
    let title = try requireTone("title", dark: dark)
    let label = try requireTone("label", dark: dark)
    let secondary = try requireTone("secondary", dark: dark)
    let titleL = luminance(title)
    let labelL = luminance(label)
    let secondaryL = luminance(secondary)
    if dark {
        try expect(titleL > labelL && labelL > secondaryL, "深色标题、名称、说明的明暗顺序反了")
    } else {
        try expect(titleL < labelL && labelL < secondaryL, "亮色标题、名称、说明的明暗顺序反了")
    }
}

private func expectReadable(_ tone: String, dark: Bool, background: MenuRGB) throws {
    let color = try requireTone(tone, dark: dark)
    let ratio = contrast(color, background)
    try expect(ratio >= 4.5, "\(tone) \(dark ? "深色" : "亮色") 对比不够：\(ratio)")
}

private func expectStatesDistinct(dark: Bool) throws {
    let ok = try requireTone("ok", dark: dark)
    let warn = try requireTone("warn", dark: dark)
    let danger = try requireTone("danger", dark: dark)
    try expect(ok != warn && warn != danger && ok != danger, "正常、预警、危险撞色了")
    if dark {
        try expect(warn.green > warn.blue + 0.25, "深色预警应是琥珀，而不是红")
        try expect(danger.red > 0.9 && danger.green > 0.4 && danger.blue > 0.4,
                   "深色危险应是柔和的红，而不是纯红")
        try expect(abs(danger.green - danger.blue) < 0.15, "深色危险的色相偏了")
    } else {
        try expect(warn.red > warn.green && warn.green > warn.blue && warn.blue < 0.05,
                   "亮色预警应是琥珀")
        try expect(danger.red > 0.6 && danger.red < 0.9 && danger.green < 0.2 && danger.blue < 0.2,
                   "亮色危险应是沉一点的红，而不是 #FF1111")
        try expect(ok.blue > ok.red && ok.blue > ok.green, "亮色正常态应是克制的蓝")
    }
    let laser = MenuRGB(red: 1, green: 17.0 / 255, blue: 17.0 / 255)
    try expect(danger != laser && warn != laser, "预警或危险仍是刺眼的纯红")
}

@main
struct MenuDetailLayoutSelfTestMain {
    static func main() {
        do {
            try run()
            print("menu detail layout self-test ok")
        } catch {
            fputs("\(error)\n", stderr)
            exit(1)
        }
    }

    private static func run() throws {
        try expect(MenuDetailLayout.textColor(tone: "nope", dark: false) == nil, "未知 tone 不应有颜色")
        try expect(MenuDetailLayout.percentRight == 168, "百分比右缘被改了")
        try expect(MenuDetailLayout.meterGap == 12, "进度轨间距被改了")
        try expect(MenuDetailLayout.meterOrigin(percentRight: nil) == 180, "缺省进度起点不对")
        try expect(MenuDetailLayout.meterOrigin(percentRight: 168) == 180, "进度应紧挨百分比右缘")
        try expect(MenuDetailLayout.meterOrigin(percentRight: nil) > MenuDetailLayout.percentRight + 8,
                   "进度轨和数字贴得太近")

        try expect(MenuDetailLayout.fraction(-5) == 0, "负数进度应是空轨")
        try expect(MenuDetailLayout.fraction(0) == 0, "0% 填充应为 0")
        try expect(MenuDetailLayout.fraction(50) == 0.5, "50% 应对半")
        try expect(MenuDetailLayout.fraction(100) == 1, "100% 应画满")
        try expect(MenuDetailLayout.fraction(140) == 1, "超过 100 应夹住")
        try expect(MenuDetailLayout.fraction(.nan) == 0, "非数字进度应是空轨")

        try expect(MenuDetailLayout.fillWidth(meterWidth: 56, fraction: 0) == 0, "0% 不该有填充")
        let sliver = MenuDetailLayout.fillWidth(meterWidth: 56, fraction: 0.01)
        try expect(sliver >= MenuDetailLayout.barHeight && sliver < 56, "很小的用量应能看见一个圆头")
        try expect(MenuDetailLayout.fillWidth(meterWidth: 56, fraction: 1) == 56, "满格应铺满轨宽")
        try expect(MenuDetailLayout.fillWidth(meterWidth: 0, fraction: 1) == 0, "没有宽度就不填充")

        try expect(MenuDetailLayout.showsMeter(progress: 0, meter: 56, actionable: false),
                   "0% 也要留出进度轨")
        try expect(!MenuDetailLayout.showsMeter(progress: 40, meter: 56, actionable: true),
                   "可点行不能画进度轨")
        try expect(!MenuDetailLayout.showsMeter(progress: nil, meter: 56, actionable: false),
                   "没有进度时不画")
        try expect(!MenuDetailLayout.showsMeter(progress: 40, meter: 0, actionable: false),
                   "宽度为 0 时不画")
        try expect(!MenuDetailLayout.showsMeter(progress: .nan, meter: 56, actionable: false),
                   "非数字进度不画")

        let white = MenuRGB(red: 1, green: 1, blue: 1)
        let darkBackground = MenuRGB(red: 44.0 / 255, green: 44.0 / 255, blue: 46.0 / 255)
        let washed = MenuRGB(red: 136.0 / 255, green: 135.0 / 255, blue: 128.0 / 255)
        for tone in ["title", "label", "secondary", "ok", "warn", "danger"] {
            try expectReadable(tone, dark: false, background: white)
            try expectReadable(tone, dark: true, background: darkBackground)
        }
        let secondary = try requireTone("secondary", dark: false)
        try expect(contrast(secondary, white) > contrast(washed, white),
                   "次要说明仍比原来的灰更发灰")
        try expectHierarchy(dark: false)
        try expectHierarchy(dark: true)
        try expectStatesDistinct(dark: false)
        try expectStatesDistinct(dark: true)

        for dark in [false, true] {
            let track = MenuDetailLayout.trackColor(dark: dark)
            let background = dark ? darkBackground : white
            let ratio = contrast(track, background)
            try expect(ratio >= 1.2 && ratio <= 3, "进度轨底色应看得见，但不要抢数字：\(ratio)")
            let ok = try requireTone("ok", dark: dark)
            let warn = try requireTone("warn", dark: dark)
            let danger = try requireTone("danger", dark: dark)
            try expect(track != warn && track != danger, "进度轨底色不应等于预警或危险")
            try expect(MenuDetailLayout.meterFill(tone: "warn", dark: dark) == warn, "预警填充应跟数字同色")
            try expect(MenuDetailLayout.meterFill(tone: "danger", dark: dark) == danger, "危险填充应跟数字同色")
            try expect(MenuDetailLayout.meterFill(tone: "ok", dark: dark) == ok,
                       "正常填充应跟数字同色")
            try expect(MenuDetailLayout.meterFill(tone: "warn", dark: dark)
                       != MenuDetailLayout.meterFill(tone: "danger", dark: dark),
                       "预警和危险的进度填充撞了")
            for tone in ["ok", "warn", "danger"] {
                let fill = try requireTone(tone, dark: dark)
                let fillRatio = contrast(fill, track)
                try expect(fillRatio >= 3.0,
                           "\(tone) \(dark ? "深色" : "亮色") 填充对底轨对比度不足：\(fillRatio)")
            }
        }

        // v0.5.3 底部刷新行 5 类单行态 + 两个边界变体：340pt 面板，右留白 31.5pt，单行不换行。
        let footerVariants: [(String, String)] = [
            ("常态（当日）", "上次更新 09:41 · 手动刷新"),
            ("跨自然日", "上次更新 01/01 23:40 · 手动刷新"),
            ("仅手动（当日）", "仅手动 · 上次更新 09:41 · 手动刷新"),
            ("仅手动（跨天压缩）", "仅手动 · 01/01 23:55 · 手动刷新"),
            ("刷新中", "上次更新 09:41 · 正在刷新…"),
            ("10 秒冷却", "已是最新（09:41） · 稍后再试"),
            ("仅启用 Claude", "Claude 同步于 09:41 · 重新读取"),
            ("首次启动无历史数据时显示 正在刷新…", "正在刷新…"),
            ("仅手动模式下处于刷新中", "仅手动 · 上次更新 09:41 · 正在刷新…"),
        ]
        let footerFont = NSFont.systemFont(ofSize: 13)
        for (name, text) in footerVariants {
            try expect(!text.contains("\n"), "页脚必须保持单行：\(name)")
            let textWidth = ceil((text as NSString).size(withAttributes: [.font: footerFont]).width)
            try expect(textWidth <= MenuDetailLayout.panelWidth - MenuDetailLayout.leadingInset - MenuDetailLayout.trailingInset,
                       "页脚宽度侵入 31.5pt 右留白：\(name) = \(textWidth)")
            try expect(textWidth + MenuDetailLayout.leadingInset + MenuDetailLayout.trailingInset <= MenuDetailLayout.panelWidth,
                       "页脚行宽超过 340pt：\(name)")
        }
        try expect(MenuDetailLayout.panelWidth == 340
                   && MenuDetailLayout.leadingInset + MenuDetailLayout.trailingInset == 48,
                   "340pt 面板或 16.5/31.5 左右留白基准被改了")

        // 属性测试：fillWidth 严格落在 [0, w]，正用量至少保留圆头且不溢出。
        var rng: UInt64 = 0x2026_1226
        func nextDouble(_ lo: Double, _ hi: Double) -> Double {
            rng = rng &* 6364136223846793005 &+ 1442695040888963407
            let u = Double(rng >> 11) / Double(1 << 53)
            return lo + u * (hi - lo)
        }
        for _ in 0..<200 {
            let w = nextDouble(-20, 300)
            let p = nextDouble(-50, 150)
            let f = MenuDetailLayout.fraction(p)
            try expect(f >= 0 && f <= 1, "fraction 越界: \(f)")
            let fw = MenuDetailLayout.fillWidth(meterWidth: w, fraction: f)
            if w <= 0 || f <= 0 {
                try expect(fw == 0, "空轨或非正宽度应返回 0")
            } else {
                try expect(fw >= min(w, MenuDetailLayout.barHeight) && fw <= w, "fillWidth 越界: \(fw) / \(w)")
            }
        }
    }
}
