// 设置窗口：分区表单、拖拽排序、凭据状态、首次引导、开机自启与退出入口。

import Cocoa

final class SettingsWindowController: NSWindowController, NSWindowDelegate {
    private let configPath: String
    private let onSaved: () -> Void
    private let onCheckUpdate: (@escaping (String) -> Void) -> Void
    private let credentialStatus: (SettingsFormLayout.CredentialKind, String) -> SettingsFormLayout.CredentialStatus
    private let onConfigureCredential: (SettingsFormLayout.CredentialKind, String, @escaping (Bool) -> Void) -> Void
    private let environmentStatus: (OnboardingGuide.Source) -> SettingsFormLayout.CredentialStatus
    private let onVerifyAgy: (@escaping (OnboardingGuide.AgyCheckResult) -> Void) -> Void
    private let claudeStatusLineStatus: () -> SettingsFormLayout.ClaudeStatusLineState
    private let onToggleClaudeStatusLine: (Bool, @escaping (SettingsFormLayout.ClaudeStatusLineState) -> Void) -> Void
    private let onDeleteClaudeKeychain: (String, @escaping (Bool, String?) -> Void) -> Void
    private let onQuit: () -> Void
    private let isInstallingUpdate: () -> Bool
    private let autoStartPresentation: () -> AutoStartPresentation
    private let onAutoStartChange: (Bool) -> AutoStartPresentation
    private let initialGuideSource: OnboardingGuide.Source?
    private let onboardingStore: OnboardingGuide.Store

    private var controls: SettingsControls?
    private var autoStartGroup: NSStackView?
    private var autoStartSwitch: NSSwitch?
    private var autoStartHelp: NSTextField?
    private var autoStartBusy = false
    private var formStack: NSStackView?
    private var formScroll: NSScrollView?
    private var advancedContainer: NSStackView?
    private var advancedDisclosure: NSButton?
    private var checkingGuide = false
    private let recheck: () -> Void
    private var codexStatus: String
    private let codexLabel = wrappingLabel("", size: 12, color: .secondaryLabelColor, maxWidth: 270)
    private lazy var detect = NSButton(title: "重新检测", target: self, action: #selector(checkCodex))
    private var claudeStatusLineState = SettingsFormLayout.ClaudeStatusLineState(enabled: false, externalModified: false, error: nil)
    private var claudeStatusLineBusy = false
    // (removed claudeModePopup: only statusLine channel remains)
    private var claudeStatusLineBox: NSStackView?
    private var claudeStatusLineButton: NSButton?
    private var claudeStatusLineReenableButton: NSButton?
    private var claudeRemoveOldKeyButton: NSButton?
    private var claudeStatusLineNotice: NSTextField?

    static func updateCodex(_ status: String?) {
        guard let ctrl = shared else { return }
        ctrl.codexStatus = status ?? "暂时离线"
        ctrl.renderCodex()
        if ctrl.checkingGuide && status == "正常" { ctrl.advanceGuide(after: .codex) }
        ctrl.checkingGuide = false
    }

    private func renderCodex() {
        codexLabel.stringValue = SettingsFormLayout.codexGuidance(codexStatus)
        detect.isEnabled = SettingsFormLayout.canCheckCodex(codexStatus)
        if guideSession?.current == .codex { renderGuide() }
        resizeDocument()
    }

    @objc private func checkCodex() {
        codexStatus = "正在检测…"
        renderCodex()
        recheck()
    }

    private var sourceOrderList: SourceOrderListView?
    private var sourceRows: [SettingsFormLayout.SourceID: SourceSettingsRow] = [:]
    private var credentialRows: [SettingsFormLayout.CredentialKind: CredentialSettingsRow] = [:]
    private var pendingAnchorSource: OnboardingGuide.Source?
    private weak var highlightedAnchorView: NSView?
    private var activeServices: [SettingsFormLayout.CredentialKind: String] = [
        .deepseek: SettingsFormLayout.CredentialKind.deepseek.defaultService,
        .claude: SettingsFormLayout.CredentialKind.claude.defaultService,
        .commandcode: SettingsFormLayout.CredentialKind.commandcode.defaultService,
        .cursor: SettingsFormLayout.CredentialKind.cursor.defaultService,
    ]
    private var guideInstalled = false
    private var guideGreeting: NSTextField?
    private var guideCard: GuideCardView?
    private var guideContent: NSStackView?
    private var guideSession: OnboardingGuide.Session?
    private var guideNotice: String?
    private var guideConfirmed: Set<OnboardingGuide.Source> = []
    private var reopenGuideButton: NSButton?
    private var didScrollToStart = false
    private var installingUpdate = false
    private var statusBeforeUpdate: String?
    private var actionRightGroup: NSStackView?
    private var statusAboveRow: NSStackView?
    private var statusMaxWidthConstraint: NSLayoutConstraint?
    private var fallbackQuitButton: NSButton?
    private static var shared: SettingsWindowController?

    static func show(
        configPath: String,
        initialGuideSource: OnboardingGuide.Source? = nil,
        onSaved: @escaping () -> Void,
        onCheckUpdate: @escaping (@escaping (String) -> Void) -> Void,
        credentialStatus: @escaping (SettingsFormLayout.CredentialKind, String) -> SettingsFormLayout.CredentialStatus,
        onConfigureCredential: @escaping (SettingsFormLayout.CredentialKind, String, @escaping (Bool) -> Void) -> Void,
        codexStatus: String?, recheck: @escaping () -> Void,
        environmentStatus: @escaping (OnboardingGuide.Source) -> SettingsFormLayout.CredentialStatus,
        onVerifyAgy: @escaping (@escaping (OnboardingGuide.AgyCheckResult) -> Void) -> Void = { $0(.notInstalled) },
        claudeStatusLineStatus: @escaping () -> SettingsFormLayout.ClaudeStatusLineState = {
            SettingsFormLayout.ClaudeStatusLineState(enabled: false, externalModified: false, error: nil)
        },
        onToggleClaudeStatusLine: @escaping (Bool, @escaping (SettingsFormLayout.ClaudeStatusLineState) -> Void) -> Void = { _, done in
            done(SettingsFormLayout.ClaudeStatusLineState(enabled: false, externalModified: false, error: "当前不可用"))
        },
        onDeleteClaudeKeychain: @escaping (String, @escaping (Bool, String?) -> Void) -> Void = { _, done in
            done(false, "当前不可用")
        },
        onQuit: @escaping () -> Void,
        isInstallingUpdate: @escaping () -> Bool,
        autoStartPresentation: @escaping () -> AutoStartPresentation,
        onAutoStartChange: @escaping (Bool) -> AutoStartPresentation
    ) {
        if let existing = shared, existing.window?.isVisible == true {
            existing.window?.makeKeyAndOrderFront(nil)
            NSApp.activate(ignoringOtherApps: true)
            existing.applyAutoStart(existing.autoStartPresentation())
            existing.setInstallingUpdate(isInstallingUpdate())
            if let source = initialGuideSource { existing.handleMenuFocus(source) }
            return
        }
        let ctrl = SettingsWindowController(
            configPath: configPath, initialGuideSource: initialGuideSource,
            onSaved: onSaved, onCheckUpdate: onCheckUpdate,
            credentialStatus: credentialStatus, onConfigureCredential: onConfigureCredential,
            codexStatus: codexStatus, recheck: recheck,
            environmentStatus: environmentStatus, onVerifyAgy: onVerifyAgy,
            claudeStatusLineStatus: claudeStatusLineStatus,
            onToggleClaudeStatusLine: onToggleClaudeStatusLine,
            onDeleteClaudeKeychain: onDeleteClaudeKeychain,
            onQuit: onQuit, isInstallingUpdate: isInstallingUpdate,
            autoStartPresentation: autoStartPresentation, onAutoStartChange: onAutoStartChange)
        shared = ctrl
        ctrl.window?.center()
        ctrl.showWindow(nil)
        NSApp.activate(ignoringOtherApps: true)
    }

    private init(
        configPath: String,
        initialGuideSource: OnboardingGuide.Source?,
        onSaved: @escaping () -> Void,
        onCheckUpdate: @escaping (@escaping (String) -> Void) -> Void,
        credentialStatus: @escaping (SettingsFormLayout.CredentialKind, String) -> SettingsFormLayout.CredentialStatus,
        onConfigureCredential: @escaping (SettingsFormLayout.CredentialKind, String, @escaping (Bool) -> Void) -> Void,
        codexStatus: String?, recheck: @escaping () -> Void,
        environmentStatus: @escaping (OnboardingGuide.Source) -> SettingsFormLayout.CredentialStatus,
        onVerifyAgy: @escaping (@escaping (OnboardingGuide.AgyCheckResult) -> Void) -> Void,
        claudeStatusLineStatus: @escaping () -> SettingsFormLayout.ClaudeStatusLineState,
        onToggleClaudeStatusLine: @escaping (Bool, @escaping (SettingsFormLayout.ClaudeStatusLineState) -> Void) -> Void,
        onDeleteClaudeKeychain: @escaping (String, @escaping (Bool, String?) -> Void) -> Void,
        onQuit: @escaping () -> Void,
        isInstallingUpdate: @escaping () -> Bool,
        autoStartPresentation: @escaping () -> AutoStartPresentation,
        onAutoStartChange: @escaping (Bool) -> AutoStartPresentation,
        onboardingStore: OnboardingGuide.Store = OnboardingGuide.Store()
    ) {
        self.configPath = configPath
        self.initialGuideSource = initialGuideSource
        self.onSaved = onSaved
        self.onCheckUpdate = onCheckUpdate
        self.credentialStatus = credentialStatus
        self.onConfigureCredential = onConfigureCredential
        self.recheck = recheck
        self.codexStatus = codexStatus ?? (OnboardingGuide.Environment.codexConfigured() ? "已安装，待登录" : "未安装 Codex")
        self.environmentStatus = environmentStatus
        self.onVerifyAgy = onVerifyAgy
        self.claudeStatusLineStatus = claudeStatusLineStatus
        self.onToggleClaudeStatusLine = onToggleClaudeStatusLine
        self.onDeleteClaudeKeychain = onDeleteClaudeKeychain
        self.onQuit = onQuit
        self.isInstallingUpdate = isInstallingUpdate
        self.autoStartPresentation = autoStartPresentation
        self.onAutoStartChange = onAutoStartChange
        self.onboardingStore = onboardingStore
        let win = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: SettingsFormLayout.windowWidth, height: 560),
            styleMask: [.titled, .closable, .miniaturizable], backing: .buffered, defer: false)
        win.title = "设置"
        win.hidesOnDeactivate = false
        win.isReleasedWhenClosed = false
        super.init(window: win)
        win.delegate = self
        install()
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError() }

    override func showWindow(_ sender: Any?) {
        super.showWindow(sender)
        window?.layoutIfNeeded()
        if let source = pendingAnchorSource {
            pendingAnchorSource = nil
            didScrollToStart = true
            scrollToAnchor(source)
        } else if !didScrollToStart {
            didScrollToStart = true
            scrollToStart()
        }
    }

    func windowWillClose(_ notification: Notification) {
        DispatchQueue.main.async { [weak self] in
            if let self, Self.shared === self { Self.shared = nil }
        }
    }

    static func updateInstallingState(_ installing: Bool) { shared?.setInstallingUpdate(installing) }

    // MARK: 界面组装

    private func install() {
        let inset = CGFloat(SettingsFormLayout.actionRowHorizontalInset)
        let contentW = CGFloat(SettingsFormLayout.actionRowContentWidth())
        let stack = makeStack(.vertical, spacing: 8)
        stack.edgeInsets = NSEdgeInsets(top: 16, left: inset, bottom: 16, right: inset)

        do {
            let form = ConfigStore.Form.read(from: try ConfigStore.load(from: configPath))
            activeServices[.deepseek] = form.keychainService
            activeServices[.claude] = form.claudeKeychainService
            activeServices[.commandcode] = form.commandcodeKeychainService
            let c = SettingsControls(
                form: form, target: self,
                applyAction: #selector(applyClicked), saveCloseAction: #selector(saveCloseClicked),
                quitAction: #selector(quitClicked), checkAction: #selector(checkClicked))
            controls = c
            c.syncNotificationControls()
            installAutoStart(into: stack)
            installGuide(into: stack)

            for section in SettingsFormLayout.sections where !section.advanced {
                if section.title == "数据源" {
                    let list = SourceOrderListView()
                    for s in form.sourceOrder {
                        let row = sourceRow(s, menu: c.menuButton(s), detail: c.detailButton(s))
                        sourceRows[s] = row
                        if s == .codex {
                            let top = makeStack(.horizontal, spacing: 8, alignment: .centerY, views: row.arrangedSubviews)
                            row.orientation = .vertical
                            row.alignment = .leading
                            row.addArrangedSubview(top)
                            row.addArrangedSubview(makeStack(.horizontal, spacing: 8, alignment: .centerY, views: [codexLabel, detect]))
                            renderCodex()
                        } else if s == .claude {
                            let top = makeStack(.horizontal, spacing: 8, alignment: .centerY, views: row.arrangedSubviews)
                            row.orientation = .vertical
                            row.alignment = .leading
                            row.addArrangedSubview(top)
                            row.addArrangedSubview(makeClaudeModeControls(initialMode: form.claudeMode))
                        }
                        list.addSourceRow(row)
                    }
                    sourceOrderList = list
                    addSection(stack, title: section.title, rows: [list])
                } else {
                    addSection(stack, title: section.title, rows: section.rows.map { view(for: $0, controls: c) })
                }
            }
            if let adv = SettingsFormLayout.sections.first(where: \.advanced) { addAdvanced(stack, section: adv, controls: c) }
            stack.addArrangedSubview(wrappingLabel(SettingsFormLayout.saveHelp, size: 12, color: .secondaryLabelColor))

            let above = makeStack(.horizontal, spacing: 0, alignment: .centerY)
            above.widthAnchor.constraint(equalToConstant: contentW).isActive = true
            above.isHidden = true
            statusAboveRow = above
            stack.addArrangedSubview(above)

            let spacer = flexSpacer(minWidth: CGFloat(SettingsFormLayout.actionRowMinSideGap))
            let right = makeStack(.horizontal, spacing: CGFloat(SettingsFormLayout.actionRowSpacing), alignment: .centerY, views: [c.status, c.applyButton, c.saveCloseButton])
            pinRequiredHorizontal(right)
            actionRightGroup = right

            let bottom = makeStack(.horizontal, spacing: CGFloat(SettingsFormLayout.actionRowSpacing), alignment: .centerY, views: [c.quitButton, spacer, right])
            bottom.widthAnchor.constraint(equalToConstant: contentW).isActive = true
            stack.addArrangedSubview(bottom)

            let maxW = c.status.widthAnchor.constraint(lessThanOrEqualToConstant: contentW)
            maxW.isActive = true
            statusMaxWidthConstraint = maxW
            updateStatusPlacement()
        } catch {
            stack.addArrangedSubview(wrappingLabel(error.localizedDescription, size: 13, color: .labelColor))
            stack.addArrangedSubview(wrappingLabel(SettingsFormLayout.configErrorHelp, size: 12, color: .secondaryLabelColor))
            let quit = makeQuitButton(target: self, action: #selector(quitClicked))
            fallbackQuitButton = quit
            let bottom = makeStack(.horizontal, spacing: CGFloat(SettingsFormLayout.actionRowSpacing), alignment: .centerY, views: [quit, flexSpacer()])
            bottom.widthAnchor.constraint(equalToConstant: contentW).isActive = true
            stack.addArrangedSubview(bottom)
            applyQuitState(SettingsFormLayout.quitControlState(isInstallingUpdate: installingUpdate), to: quit)
        }

        mount(stack)
        updateStatusPlacement()
        setInstallingUpdate(isInstallingUpdate())
    }

    // MARK: 操作响应与保存

    @objc private func applyClicked() { finish(after: .apply) }
    @objc private func saveCloseClicked() { finish(after: .saveAndClose) }
    @objc func notificationControlsChanged(_ sender: Any?) { controls?.syncNotificationControls() }
    @objc private func quitClicked() {
        if SettingsFormLayout.quitAction(isInstallingUpdate: installingUpdate) == .quitWithoutSaving { onQuit() }
    }

    private func setInstallingUpdate(_ installing: Bool) {
        guard installingUpdate != installing else { return }
        installingUpdate = installing
        let st = SettingsFormLayout.quitControlState(isInstallingUpdate: installing)
        applyQuitState(st, to: controls?.quitButton)
        applyQuitState(st, to: fallbackQuitButton)
        if let override = st.statusOverride {
            statusBeforeUpdate = controls?.status.stringValue ?? ""
            setStatus(override)
        } else {
            let prev = statusBeforeUpdate ?? ""
            statusBeforeUpdate = nil
            setStatus(prev)
        }
    }

    private func applyQuitState(_ st: SettingsFormLayout.QuitControlState, to button: NSButton?) {
        button?.title = st.title
        button?.isEnabled = st.isEnabled
        button?.toolTip = st.toolTip
        button?.setAccessibilityHelp(st.accessibilityHelp ?? "")
    }

    private func setStatus(_ text: String) {
        guard let controls else { return }
        if installingUpdate && text != SettingsFormLayout.updateInstallingStatus {
            statusBeforeUpdate = text
            controls.status.stringValue = SettingsFormLayout.updateInstallingStatus
        } else {
            controls.status.stringValue = text
        }
        updateStatusPlacement()
    }

    private func updateStatusPlacement() {
        guard let c = controls, let right = actionRightGroup, let above = statusAboveRow else { return }
        let st = c.status, contentW = CGFloat(SettingsFormLayout.actionRowContentWidth()), text = st.stringValue
        let measured = ceil((text as NSString).size(withAttributes: [.font: st.font ?? .systemFont(ofSize: 12)]).width) + 2
        let placement = SettingsFormLayout.actionRowStatusPlacement(
            contentWidth: Double(contentW),
            quitWidth: Double(c.quitButton.fittingSize.width),
            applyWidth: Double(c.applyButton.fittingSize.width),
            saveCloseWidth: Double(c.saveCloseButton.fittingSize.width),
            statusWidth: text.isEmpty ? 0 : Double(measured))
        switch placement {
        case .inline(let maxW):
            if st.superview !== right { above.removeArrangedSubview(st); st.removeFromSuperview(); right.insertArrangedSubview(st, at: 0) }
            above.isHidden = true
            st.maximumNumberOfLines = 1; st.lineBreakMode = .byTruncatingTail
            st.setContentHuggingPriority(.required, for: .horizontal)
            statusMaxWidthConstraint?.constant = CGFloat(maxW)
        case .aboveRow:
            if st.superview !== above { right.removeArrangedSubview(st); st.removeFromSuperview(); above.addArrangedSubview(st) }
            above.isHidden = text.isEmpty
            st.maximumNumberOfLines = 0; st.lineBreakMode = .byWordWrapping; st.preferredMaxLayoutWidth = contentW
            st.setContentHuggingPriority(.defaultLow, for: .horizontal)
            statusMaxWidthConstraint?.constant = contentW
        }
        st.isHidden = text.isEmpty
        resizeDocument()
    }

    private func finish(after action: SettingsFormLayout.SaveAction) {
        let outcome = writeConfig()
        guard SettingsFormLayout.shouldCloseWindow(after: action, succeeded: outcome.succeeded) else { return }
        if outcome.fetchClamped, let window {
            let alert = NSAlert()
            alert.messageText = "已按最低值保存"
            alert.informativeText = "「\(SettingsFormLayout.fieldLabel(for: .cacheFetch))」不能低于 \(ConfigStore.minimumCacheFetchSeconds) 秒，已调整为 \(ConfigStore.minimumCacheFetchSeconds) 秒并保存。"
            alert.addButton(withTitle: "好")
            alert.beginSheetModal(for: window) { [weak self] _ in self?.window?.close() }
            return
        }
        window?.close()
    }

    private func writeConfig() -> (succeeded: Bool, fetchClamped: Bool) {
        guard let c = controls else { return (false, false) }
        let dsSvc = c.service.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let clSvc = c.claudeService.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        let ccSvc = c.commandcodeService.stringValue.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !dsSvc.isEmpty, !clSvc.isEmpty, !ccSvc.isEmpty else { showAlert("钥匙串服务名不能为空。"); return (false, false) }
        guard
            let low = requireNumber(c.lowBalance, row: .lowBalance),
            let width = requireNumber(c.barWidth, row: .barWidth),
            let warn = requireNumber(c.warn, row: .warn),
            let danger = requireNumber(c.danger, row: .danger),
            let fetch = requireNumber(c.cacheFetch, row: .cacheFetch)
        else { return (false, false) }
        guard warn.doubleValue <= danger.doubleValue else {
            showAlert("「预警」阈值不能大于「危险」阈值。")
            return (false, false)
        }

        let (clampedFetch, fetchClamped) = ConfigStore.clampCacheFetch(fetch)
        var places: [SettingsFormLayout.SourceID: ConfigStore.SourcePlaces] = [:]
        for s in SettingsFormLayout.SourceID.allCases {
            places[s] = ConfigStore.SourcePlaces(menu: c.menuButton(s).state == .on, detail: c.detailButton(s).state == .on)
        }
        let refreshPreset: ConfigStore.RefreshPreset
        switch c.refreshPresetPopup.indexOfSelectedItem {
        case 1: refreshPreset = .eco
        case 2: refreshPreset = .manual
        default: refreshPreset = .auto
        }
        let leadOptions = ConfigStore.depleteLeadMinutesOptions
        let leadIndex = min(max(c.depleteLeadPopup.indexOfSelectedItem, 0), leadOptions.count - 1)
        let form = ConfigStore.Form(
            places: places,
            keychainService: dsSvc, claudeKeychainService: clSvc, claudeMode: selectedClaudeMode(),
            commandcodeKeychainService: ccSvc,
            lowBalanceThreshold: low, showBars: c.showBars.state == .on, barWidth: width,
            cacheFetch: clampedFetch, warn: warn, danger: danger,
            autoUpdate: c.autoUpdate.state == .on, notificationsEnabled: c.notifications.state == .on,
            sourceOrder: sourceOrderList?.currentOrder ?? SettingsFormLayout.defaultSourceOrder,
            refreshPreset: refreshPreset,
            notificationsDeplete: c.notificationsDeplete.state == .on,
            notificationsDepleteLeadMinutes: leadOptions[leadIndex],
            notificationsResetRecovery: c.notificationsResetRecovery.state == .on,
            notificationsAuthExpired: c.notificationsAuthExpired.state == .on)
        do {
            let root = try ConfigStore.load(from: configPath)
            form.write(into: root)
            try ConfigStore.save(root, to: configPath)
            let savedCache = (root["display"] as? NSDictionary)?["cacheSeconds"] as? NSDictionary
            if savedCache?["fetch"] == nil {
                c.cacheFetch.stringValue = ConfigStore.formatNumber(
                    NSNumber(value: ConfigStore.defaultCacheFetchSeconds))
            }
        } catch {
            showAlert(error.localizedDescription)
            return (false, false)
        }
        if fetchClamped {
            c.cacheFetch.stringValue = ConfigStore.formatNumber(clampedFetch)
            setStatus("已保存（网络缓存已钳制为 \(ConfigStore.minimumCacheFetchSeconds) 秒）")
        } else {
            setStatus("已保存，下一轮刷新生效。")
        }
        activeServices[.deepseek] = dsSvc
        activeServices[.claude] = clSvc
        activeServices[.commandcode] = ccSvc
        for k: SettingsFormLayout.CredentialKind in [.deepseek, .claude, .commandcode] {
            credentialRows[k]?.update(status: credentialStatus(k, activeServices[k]!))
        }
        renderClaudeStatusLine()
        onSaved()
        return (true, fetchClamped)
    }

    // MARK: Claude 数据来源（statusLine / sessionKey）

    private func selectedClaudeMode() -> ConfigStore.ClaudeMode {
        .statusline
    }

    private func makeClaudeModeControls(initialMode: ConfigStore.ClaudeMode) -> NSView {
        claudeStatusLineState = claudeStatusLineStatus()

        let toggleBtn = NSButton(
            title: claudeStatusLineState.buttonTitle,
            target: self,
            action: #selector(toggleClaudeStatusLineClicked))
        toggleBtn.bezelStyle = .rounded
        toggleBtn.controlSize = .small
        toggleBtn.identifier = NSUserInterfaceItemIdentifier("claude.statusline.toggle")
        claudeStatusLineButton = toggleBtn

        let reenableBtn = NSButton(
            title: SettingsFormLayout.claudeStatusLineReenableTitle,
            target: self,
            action: #selector(reenableClaudeStatusLineClicked))
        reenableBtn.bezelStyle = .rounded
        reenableBtn.controlSize = .small
        reenableBtn.identifier = NSUserInterfaceItemIdentifier("claude.statusline.reenable")
        claudeStatusLineReenableButton = reenableBtn

        let removeBtn = NSButton(
            title: SettingsFormLayout.claudeRemoveOldKeyTitle,
            target: self,
            action: #selector(removeOldClaudeKeyClicked))
        removeBtn.bezelStyle = .rounded
        removeBtn.controlSize = .small
        removeBtn.identifier = NSUserInterfaceItemIdentifier("claude.statusline.removeOldKey")
        claudeRemoveOldKeyButton = removeBtn

        let btnRow = makeStack(.horizontal, spacing: 8, alignment: .centerY, views: [toggleBtn, reenableBtn, removeBtn])
        let help = wrappingLabel(SettingsFormLayout.claudeStatusLineHelp, size: 11, color: .secondaryLabelColor, maxWidth: 360)
        let notice = wrappingLabel("", size: 11, color: .systemRed, maxWidth: 360)
        notice.isHidden = true
        notice.identifier = NSUserInterfaceItemIdentifier("claude.statusline.notice")
        claudeStatusLineNotice = notice

        let box = makeStack(.vertical, spacing: 4, alignment: .leading, views: [btnRow, help, notice])
        box.edgeInsets = NSEdgeInsets(top: 2, left: 0, bottom: 2, right: 0)
        claudeStatusLineBox = box

        let wrapper = makeStack(.vertical, spacing: 6, alignment: .leading, views: [box])
        wrapper.edgeInsets = NSEdgeInsets(top: 2, left: 20, bottom: 2, right: 0)
        renderClaudeStatusLine()
        return wrapper
    }

    private func renderClaudeStatusLine() {
        let isStatusLine = selectedClaudeMode() == .statusline
        claudeStatusLineBox?.isHidden = !isStatusLine
        claudeStatusLineButton?.title = claudeStatusLineState.buttonTitle
        claudeStatusLineButton?.isEnabled = !claudeStatusLineBusy
        claudeStatusLineReenableButton?.isHidden = !(isStatusLine && claudeStatusLineState.showsReenableAfterExternal)
        claudeStatusLineReenableButton?.isEnabled = !claudeStatusLineBusy

        let clSvc = activeServices[.claude] ?? SettingsFormLayout.CredentialKind.claude.defaultService
        let hasOldKey = credentialStatus(.claude, clSvc) != .missing
        claudeRemoveOldKeyButton?.isHidden = !(isStatusLine && hasOldKey)
        claudeRemoveOldKeyButton?.isEnabled = !claudeStatusLineBusy

        let msg = claudeStatusLineState.noticeText
        claudeStatusLineNotice?.stringValue = msg
        claudeStatusLineNotice?.isHidden = msg.isEmpty
        if guideSession?.current == .claude { renderGuide() }
        resizeDocument()
    }

    // claudeModeChanged / persistClaudeMode removed: only statusLine channel remains.

    @objc private func toggleClaudeStatusLineClicked() {
        guard !claudeStatusLineBusy else { return }
        switch claudeStatusLineState.primaryAction {
        case .enable:
            runClaudeStatusLineToggle(enable: true)
        case .disable:
            runClaudeStatusLineToggle(enable: false, refreshStatusAfterClear: false)
        case .clearExternal:
            // 外部修改时先走 disable 保护路径：保留用户外部配置、清除 Wane 失效状态
            runClaudeStatusLineToggle(enable: false, refreshStatusAfterClear: true)
        }
    }

    @objc private func reenableClaudeStatusLineClicked() {
        guard !claudeStatusLineBusy, let window else { return }
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = SettingsFormLayout.claudeStatusLineReenableConfirmTitle
        alert.informativeText = SettingsFormLayout.claudeStatusLineReenableConfirmBody
        alert.addButton(withTitle: SettingsFormLayout.claudeStatusLineReenableTitle)
        alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: window) { [weak self] response in
            guard let self, response == .alertFirstButtonReturn else { return }
            self.runClaudeStatusLineToggle(enable: true)
        }
    }

    private func runClaudeStatusLineToggle(enable: Bool, refreshStatusAfterClear: Bool = false) {
        claudeStatusLineBusy = true
        renderClaudeStatusLine()
        onToggleClaudeStatusLine(enable) { [weak self] newState in
            guard let self else { return }
            self.claudeStatusLineBusy = false
            if refreshStatusAfterClear {
                self.claudeStatusLineState = self.claudeStatusLineStatus()
                self.onSaved()
            } else {
                self.claudeStatusLineState = newState
                if enable && newState.enabled {
                    self.onSaved()
                } else if !enable && !newState.enabled {
                    self.onSaved()
                }
            }
            self.renderClaudeStatusLine()
        }
    }

    @objc private func removeOldClaudeKeyClicked() {
        guard !claudeStatusLineBusy, let window else { return }
        let alert = NSAlert()
        alert.alertStyle = .warning
        alert.messageText = SettingsFormLayout.claudeRemoveOldKeyConfirmTitle
        alert.informativeText = SettingsFormLayout.claudeRemoveOldKeyConfirmBody
        alert.addButton(withTitle: SettingsFormLayout.claudeRemoveOldKeyTitle)
        alert.addButton(withTitle: "取消")
        alert.beginSheetModal(for: window) { [weak self] response in
            guard let self, response == .alertFirstButtonReturn else { return }
            let clSvc = self.activeServices[.claude] ?? SettingsFormLayout.CredentialKind.claude.defaultService
            self.claudeStatusLineBusy = true
            self.renderClaudeStatusLine()
            self.onDeleteClaudeKeychain(clSvc) { [weak self] ok, err in
                guard let self else { return }
                self.claudeStatusLineBusy = false
                if ok {
                    self.credentialRows[.claude]?.update(status: .missing)
                    self.claudeStatusLineState.error = nil
                } else {
                    self.claudeStatusLineState.error = err ?? "移除旧密钥失败"
                }
                self.renderClaudeStatusLine()
            }
        }
    }

    @objc private func checkClicked() {
        controls?.updateStatus.stringValue = "正在检查…"
        onCheckUpdate { [weak self] msg in self?.controls?.updateStatus.stringValue = msg }
    }

    @objc private func toggleAdvanced(_ sender: NSButton) {
        guard let disclosure = advancedDisclosure else { return }
        if sender !== disclosure { disclosure.state = disclosure.state == .on ? .off : .on }
        advancedContainer?.isHidden = disclosure.state != .on
        resizeDocument()
    }

    private func requireNumber(_ field: NSTextField, row: SettingsFormLayout.Row) -> NSNumber? {
        if let n = ConfigStore.parseNumber(field.stringValue) { return n }
        showAlert("「\(SettingsFormLayout.fieldLabel(for: row))」需要填写数字。")
        return nil
    }

    private func showAlert(_ message: String) {
        guard let window else { return }
        let alert = NSAlert()
        alert.messageText = "无法保存"
        alert.informativeText = message
        alert.addButton(withTitle: "好")
        alert.beginSheetModal(for: window)
    }

    // MARK: 开机自启

    private func installAutoStart(into stack: NSStackView) {
        let label = NSTextField(labelWithString: AutoStartCopy.label)
        label.font = .systemFont(ofSize: 13, weight: .semibold)
        label.setContentHuggingPriority(.required, for: .horizontal)
        let toggle = NSSwitch()
        toggle.target = self; toggle.action = #selector(autoStartToggled(_:))
        toggle.identifier = NSUserInterfaceItemIdentifier("autostart.switch")
        toggle.setAccessibilityLabel(AutoStartCopy.label)
        toggle.setContentHuggingPriority(.required, for: .horizontal)

        let row = makeStack(.horizontal, spacing: 8, alignment: .centerY, views: [label, flexSpacer(), toggle])
        row.widthAnchor.constraint(equalToConstant: 400).isActive = true
        let help = wrappingLabel("", size: 12, color: .secondaryLabelColor, maxWidth: 330)
        help.identifier = NSUserInterfaceItemIdentifier("autostart.help")
        let group = makeStack(.vertical, spacing: 2, views: [row, help])
        group.widthAnchor.constraint(equalToConstant: 400).isActive = true
        autoStartGroup = group; autoStartSwitch = toggle; autoStartHelp = help
        stack.addArrangedSubview(group)
        stack.setCustomSpacing(14, after: group)
        applyAutoStart(autoStartPresentation())
    }

    private func applyAutoStart(_ presentation: AutoStartPresentation, busy: Bool = false) {
        guard let toggle = autoStartSwitch, let help = autoStartHelp else { return }
        preserveScroll {
            toggle.state = presentation.isOn ? .on : .off
            toggle.isEnabled = presentation.isControlEnabled && !busy
            let text = AutoStartCopy.detailText(for: presentation, busy: busy)
            help.stringValue = text
            help.isHidden = text.isEmpty
            resizeDocument()
        }
    }

    @objc private func autoStartToggled(_ sender: NSSwitch) {
        guard !autoStartBusy else { return }
        autoStartBusy = true
        preserveScroll { autoStartHelp?.stringValue = AutoStartCopy.confirming; resizeDocument() }
        let presentation = onAutoStartChange(sender.state == .on)
        autoStartBusy = false
        applyAutoStart(presentation)
    }

    private func preserveScroll(_ work: () -> Void) {
        let origin = formScroll?.contentView.bounds.origin
        work()
        if let origin, let scroll = formScroll {
            scroll.contentView.scroll(to: origin)
            scroll.reflectScrolledClipView(scroll.contentView)
        }
    }

    // MARK: 配置引导

    private func guideStatus(for source: OnboardingGuide.Source) -> SettingsFormLayout.CredentialStatus {
        if guideConfirmed.contains(source) { return .configured }
        if let kind = source.credentialKind { return credentialStatus(kind, activeServices[kind] ?? kind.defaultService) }
        return environmentStatus(source)
    }

    private func installGuide(into stack: NSStackView) {
        let card = GuideCardView()
        card.orientation = .vertical; card.alignment = .leading; card.spacing = 6
        card.edgeInsets = NSEdgeInsets(top: 12, left: 14, bottom: 12, right: 14)
        card.wantsLayer = true; card.identifier = NSUserInterfaceItemIdentifier("onboarding.card"); card.isHidden = true
        card.widthAnchor.constraint(equalToConstant: 400).isActive = true

        let content = makeStack(.vertical, spacing: 6)
        content.widthAnchor.constraint(equalToConstant: 372).isActive = true
        card.addArrangedSubview(content)
        guideCard = card; guideContent = content

        let reopen = NSButton(title: "重新打开配置引导", target: self, action: #selector(reopenGuideClicked))
        reopen.bezelStyle = .rounded; reopen.controlSize = .small; reopen.font = .systemFont(ofSize: 12)
        reopen.identifier = NSUserInterfaceItemIdentifier("onboarding.reopen"); reopen.isHidden = true
        reopenGuideButton = reopen

        let greeting = NSTextField(labelWithString: AutoStartOnboardingCopy.notEnabled)
        greeting.font = .systemFont(ofSize: 12); greeting.textColor = .secondaryLabelColor
        greeting.identifier = NSUserInterfaceItemIdentifier("onboarding.location"); greeting.isHidden = true
        guideGreeting = greeting

        stack.addArrangedSubview(greeting); stack.addArrangedSubview(card); stack.addArrangedSubview(reopen)
        stack.setCustomSpacing(8, after: greeting); stack.setCustomSpacing(8, after: card); stack.setCustomSpacing(14, after: reopen)
        guideInstalled = true

        let allUnconfigured = !OnboardingGuide.Source.allCases.contains { guideStatus(for: $0) == .configured }
        let autoShow = onboardingStore.shouldAutoShow(allSourcesUnconfigured: allUnconfigured)
        let playGuide = SettingsFormLayout.shouldPlayOnboardingGuide(
            isFinished: onboardingStore.isFinished,
            allSourcesUnconfigured: allUnconfigured,
            autoShow: autoShow)
        if let focus = initialGuideSource, playGuide {
            beginGuide(session: onboardingStore.manualSession(focus: focus))
        } else if playGuide {
            beginGuide(session: onboardingStore.resumeSession())
        } else {
            if let focus = initialGuideSource { pendingAnchorSource = focus }
            reopen.isHidden = false
        }
    }

    private func handleMenuFocus(_ source: OnboardingGuide.Source) {
        if guideSession != nil {
            presentGuide(focus: source)
        } else {
            scrollToAnchor(source)
        }
    }

    private func presentGuide(focus: OnboardingGuide.Source?) {
        guard guideInstalled else { return }
        beginGuide(session: onboardingStore.manualSession(focus: focus))
        scrollToStart()
    }

    @objc private func reopenGuideClicked() { beginGuide(session: onboardingStore.manualSession()) }

    private func beginGuide(session: OnboardingGuide.Session) {
        guideSession = session; guideNotice = nil
        guard !session.isComplete else { onboardingStore.save(session); finishGuide(); return }
        autoStartGroup?.isHidden = true; guideGreeting?.isHidden = false; guideCard?.isHidden = false; reopenGuideButton?.isHidden = true
        renderGuide(); resizeDocument()
    }

    private func finishGuide() {
        guideSession = nil; guideNotice = nil
        autoStartGroup?.isHidden = false; guideGreeting?.isHidden = true; guideCard?.isHidden = true; reopenGuideButton?.isHidden = false
        guideContent?.arrangedSubviews.forEach { guideContent?.removeArrangedSubview($0); $0.removeFromSuperview() }
        resizeDocument()
    }

    private func renderGuide() {
        guard let content = guideContent, let session = guideSession, let source = session.current else { return }
        content.arrangedSubviews.forEach { content.removeArrangedSubview($0); $0.removeFromSuperview() }
        let heading = NSTextField(labelWithString: "配置引导"); heading.font = .boldSystemFont(ofSize: 13)
        let progress = NSTextField(labelWithString: "\(session.position) / \(session.sources.count)")
        progress.font = .systemFont(ofSize: 12); progress.textColor = .secondaryLabelColor
        progress.identifier = NSUserInterfaceItemIdentifier("onboarding.progress")
        let header = makeStack(.horizontal, spacing: 10, alignment: .centerY, views: [heading, progress])
        content.addArrangedSubview(header); content.setCustomSpacing(4, after: header)

        let title = NSTextField(labelWithString: source.title); title.font = .boldSystemFont(ofSize: 13)
        title.identifier = NSUserInterfaceItemIdentifier("onboarding.source")
        content.addArrangedSubview(title)

        for (h, body) in [("为什么需要", source.why), ("怎么获得", source.how), (source.verifyHeading, source.verify)] {
            let l = NSTextField(labelWithString: h); l.font = .systemFont(ofSize: 11, weight: .semibold); l.textColor = .secondaryLabelColor
            content.addArrangedSubview(l); content.setCustomSpacing(2, after: l)
            content.addArrangedSubview(wrappingLabel(body, size: 12, color: .labelColor, maxWidth: 368))
        }
        let st = guideStatus(for: source)
        let description = source == .codex ? OnboardingGuide.codexDescription(codexStatus) : st.badgeText
        let stLabel = NSTextField(labelWithString: "当前状态：\(description)")
        stLabel.font = .systemFont(ofSize: 12); stLabel.textColor = .secondaryLabelColor
        stLabel.identifier = NSUserInterfaceItemIdentifier("onboarding.status")
        content.addArrangedSubview(stLabel)
        if let guideNotice {
            let n = wrappingLabel(guideNotice, size: 12, color: .systemRed, maxWidth: 368)
            n.identifier = NSUserInterfaceItemIdentifier("onboarding.notice")
            content.addArrangedSubview(n)
        }
        let primaryTitle: String
        if source == .codex {
            primaryTitle = "重新检测"
        } else if source == .claude {
            primaryTitle = st == .configured ? "已启用，继续" : SettingsFormLayout.claudeStatusLineEnableTitle
        } else if source.credentialKind != nil {
            primaryTitle = st == .missing ? "配置并立即验证" : "更换并立即验证"
        } else {
            primaryTitle = "立即验证"
        }
        let primary = NSButton(title: primaryTitle, target: self, action: #selector(guidePrimaryClicked))
        primary.isEnabled = (source != .codex || codexStatus != "正在检测…") && (source != .claude || !claudeStatusLineBusy)
        primary.bezelStyle = .rounded; primary.identifier = NSUserInterfaceItemIdentifier("onboarding.primary")
        let skip = NSButton(title: "跳过此步", target: self, action: #selector(guideSkipClicked))
        skip.bezelStyle = .rounded; skip.identifier = NSUserInterfaceItemIdentifier("onboarding.skip")
        content.addArrangedSubview(makeStack(.horizontal, spacing: 8, alignment: .centerY, views: [primary, skip]))
    }

    @objc private func guideSkipClicked() {
        guard var session = guideSession else { return }
        _ = session.skipCurrent()
        onboardingStore.save(session)
        guard !session.isComplete else { finishGuide(); return }
        guideSession = session; guideNotice = nil; renderGuide(); resizeDocument()
    }

    @objc private func guidePrimaryClicked() {
        guard let session = guideSession, let source = session.current else { return }
        if let kind = source.credentialKind {
            guideNotice = nil
            onConfigureCredential(kind, activeServices[kind] ?? kind.defaultService) { [weak self] ok in
                guard let self, self.guideSession?.current == source else { return }
                if ok {
                    self.guideConfirmed.insert(source)
                    self.credentialRows[kind]?.update(status: .configured)
                    if kind == .commandcode { self.controls?.detailButton(.commandcode).state = .on }
                    self.advanceGuide(after: source)
                } else {
                    self.guideNotice = "未通过校验，未写入；可重试或跳过此步。"
                    self.renderGuide(); self.resizeDocument()
                }
            }
            return
        }
        if source == .codex { checkingGuide = true; checkCodex(); return }
        if source == .claude {
            if guideStatus(for: .claude) == .configured {
                advanceGuide(after: .claude)
                return
            }
            guard !claudeStatusLineBusy else { return }
            claudeStatusLineBusy = true
            guideNotice = nil
            renderGuide()
            onToggleClaudeStatusLine(true) { [weak self] newState in
                guard let self else { return }
                self.claudeStatusLineBusy = false
                self.claudeStatusLineState = newState
                if newState.enabled {
                    self.onSaved()
                    self.renderClaudeStatusLine()
                    if self.guideSession?.current == .claude {
                        self.guideConfirmed.insert(.claude)
                        self.advanceGuide(after: .claude)
                    }
                } else {
                    self.guideNotice = newState.error ?? "启用失败，可重试或跳过此步。"
                    self.renderClaudeStatusLine()
                    if self.guideSession?.current == .claude {
                        self.renderGuide()
                        self.resizeDocument()
                    }
                }
            }
            return
        }
        if source == .agy {
            onVerifyAgy { [weak self] result in
                guard let self, self.guideSession?.current == source else { return }
                switch result {
                case .success:
                    self.guideConfirmed.insert(source)
                    self.advanceGuide(after: source)
                default:
                    self.guideNotice = result.notice
                    self.renderGuide(); self.resizeDocument()
                }
            }
            return
        }
        if environmentStatus(source) == .configured { advanceGuide(after: source); return }
        guideNotice = "还没找到 agy 命令：请先安装并登录官方 Antigravity CLI，再验证，或跳过此步。"
        renderGuide(); resizeDocument()
    }

    private func advanceGuide(after source: OnboardingGuide.Source) {
        guard var session = guideSession, session.current == source else { return }
        _ = session.completeCurrent()
        onboardingStore.save(session)
        guard !session.isComplete else { finishGuide(); return }
        guideSession = session; guideNotice = nil; renderGuide(); resizeDocument()
    }

    // MARK: 分区与滚动容器

    private func addSection(_ stack: NSStackView, title: String, rows: [NSView]) {
        let header = NSTextField(labelWithString: title); header.font = .boldSystemFont(ofSize: 13)
        stack.addArrangedSubview(header); stack.setCustomSpacing(4, after: header)
        for (idx, row) in rows.enumerated() {
            stack.addArrangedSubview(row)
            if idx == rows.count - 1 { stack.setCustomSpacing(14, after: row) }
        }
    }

    private func addAdvanced(_ stack: NSStackView, section: SettingsFormLayout.Section, controls: SettingsControls) {
        let disclosure = NSButton()
        disclosure.setButtonType(.onOff); disclosure.bezelStyle = .disclosure; disclosure.title = ""
        disclosure.setAccessibilityLabel(section.title)
        disclosure.state = SettingsFormLayout.advancedStartsCollapsed ? .off : .on
        disclosure.target = self; disclosure.action = #selector(toggleAdvanced(_:))
        let title = NSButton()
        title.title = section.title; title.setButtonType(.momentaryChange); title.isBordered = false
        title.font = .boldSystemFont(ofSize: 13); title.target = self; title.action = #selector(toggleAdvanced(_:))
        let header = makeStack(.horizontal, spacing: 4, alignment: .centerY, views: [disclosure, title])
        stack.addArrangedSubview(header); stack.setCustomSpacing(4, after: header)

        let box = makeStack(.vertical, spacing: 8)
        box.edgeInsets = NSEdgeInsets(top: 2, left: 18, bottom: 4, right: 0)
        section.rows.forEach { box.addArrangedSubview(view(for: $0, controls: controls)) }
        box.isHidden = SettingsFormLayout.advancedStartsCollapsed
        stack.addArrangedSubview(box); stack.setCustomSpacing(14, after: box)
        advancedDisclosure = disclosure; advancedContainer = box
    }

    private func view(for row: SettingsFormLayout.Row, controls c: SettingsControls) -> NSView {
        switch row {
        case .source(let s): return sourceRow(s, menu: c.menuButton(s), detail: c.detailButton(s))
        case .credential(let kind):
            let svc = activeServices[kind] ?? kind.defaultService
            let r = CredentialSettingsRow(
                kind: kind, status: credentialStatus(kind, svc),
                onConfigure: { [weak self] in
                    guard let self else { return }
                    self.onConfigureCredential(kind, self.activeServices[kind] ?? kind.defaultService) { [weak self] ok in
                        guard ok else { return }
                        self?.credentialRows[kind]?.update(status: .configured)
                        if kind == .commandcode { self?.controls?.detailButton(.commandcode).state = .on }
                    }
                },
                onTopUp: kind == .deepseek ? {
                    if let url = URL(string: "https://platform.deepseek.com/top_up") { NSWorkspace.shared.open(url) }
                } : nil)
            credentialRows[kind] = r
            return r
        case .commandcodeHelp: return wrappingLabel(SettingsFormLayout.commandcodeHelp, size: 12, color: .secondaryLabelColor)
        case .credentialHelp: return wrappingLabel(SettingsFormLayout.credentialHelp, size: 12, color: .secondaryLabelColor)
        case .notifications: return c.notifications
        case .notificationsDeplete:
            let row = makeStack(.horizontal, spacing: 6, alignment: .centerY,
                                views: [c.notificationsDeplete, c.depleteLeadLabel, c.depleteLeadPopup])
            row.edgeInsets = NSEdgeInsets(
                top: 0, left: CGFloat(SettingsFormLayout.notificationChildrenIndent), bottom: 0, right: 0)
            return row
        case .notificationsResetRecovery:
            let help = makeStack(.vertical, spacing: 2, alignment: .leading, views: [c.resetRecoveryHelp])
            help.edgeInsets = NSEdgeInsets(
                top: 0, left: CGFloat(SettingsFormLayout.notificationSubHelpIndent), bottom: 0, right: 0)
            let row = makeStack(.vertical, spacing: 4, alignment: .leading, views: [c.notificationsResetRecovery, help])
            row.edgeInsets = NSEdgeInsets(
                top: 0, left: CGFloat(SettingsFormLayout.notificationChildrenIndent), bottom: 0, right: 0)
            return row
        case .notificationsAuthExpired:
            let row = makeStack(.horizontal, spacing: 6, alignment: .centerY, views: [c.notificationsAuthExpired])
            row.edgeInsets = NSEdgeInsets(
                top: 0, left: CGFloat(SettingsFormLayout.notificationChildrenIndent), bottom: 0, right: 0)
            return row
        case .notificationHelp: return wrappingLabel(SettingsFormLayout.notificationHelp, size: 12, color: .secondaryLabelColor)
        case .warn: return labeledRow(SettingsFormLayout.fieldLabel(for: row), c.warn)
        case .danger: return labeledRow(SettingsFormLayout.fieldLabel(for: row), c.danger)
        case .lowBalance: return labeledRow(SettingsFormLayout.fieldLabel(for: row), c.lowBalance)
        case .showBars: return c.showBars
        case .barWidth: return labeledRow(SettingsFormLayout.fieldLabel(for: row), c.barWidth)
        case .autoUpdate: return c.autoUpdate
        case .updateHelp: return wrappingLabel(SettingsFormLayout.updateHelp, size: 12, color: .secondaryLabelColor)
        case .checkUpdate: return c.checkButton
        case .updateStatus: return c.updateStatus
        case .advancedHint: return wrappingLabel(SettingsFormLayout.advancedHint, size: 12, color: .secondaryLabelColor)
        case .deepseekService: return labeledRow(SettingsFormLayout.fieldLabel(for: row), c.service)
        case .claudeService: return labeledRow(SettingsFormLayout.fieldLabel(for: row), c.claudeService)
        case .commandcodeService: return labeledRow(SettingsFormLayout.fieldLabel(for: row), c.commandcodeService)
        case .cacheFetch: return labeledRow(SettingsFormLayout.fieldLabel(for: row), c.cacheFetch)
        case .refreshPreset: return labeledRow(SettingsFormLayout.fieldLabel(for: row), c.refreshPresetPopup)
        case .configPath: return pathRow(SettingsFormLayout.fieldLabel(for: row), configPath)
        }
    }

    private func mount(_ stack: NSStackView) {
        let width = CGFloat(SettingsFormLayout.windowWidth)
        stack.translatesAutoresizingMaskIntoConstraints = false
        stack.setContentHuggingPriority(.required, for: .vertical)
        stack.setContentCompressionResistancePriority(.required, for: .vertical)

        let document = FlippedView(frame: NSRect(x: 0, y: 0, width: width, height: 10))
        document.addSubview(stack)
        NSLayoutConstraint.activate([
            stack.topAnchor.constraint(equalTo: document.topAnchor),
            stack.leadingAnchor.constraint(equalTo: document.leadingAnchor),
            stack.widthAnchor.constraint(equalToConstant: width),
        ])
        let scroll = NSScrollView()
        scroll.translatesAutoresizingMaskIntoConstraints = false
        scroll.hasVerticalScroller = true; scroll.hasHorizontalScroller = false; scroll.autohidesScrollers = true
        scroll.scrollerStyle = .overlay; scroll.drawsBackground = true; scroll.borderType = .noBorder; scroll.backgroundColor = .windowBackgroundColor
        let clip = FlippedClipView(); clip.drawsBackground = false
        scroll.contentView = clip; scroll.documentView = document; document.autoresizingMask = []

        let content = NSView(); content.addSubview(scroll); window?.contentView = content
        NSLayoutConstraint.activate([
            scroll.topAnchor.constraint(equalTo: content.topAnchor), scroll.leadingAnchor.constraint(equalTo: content.leadingAnchor),
            scroll.trailingAnchor.constraint(equalTo: content.trailingAnchor), scroll.bottomAnchor.constraint(equalTo: content.bottomAnchor),
        ])
        let visible = NSScreen.main?.visibleFrame.height ?? CGFloat(SettingsFormLayout.referenceVisibleHeight())
        let cap = CGFloat(SettingsFormLayout.maxContentHeight(visibleHeight: Double(visible)))
        window?.setContentSize(NSSize(width: width, height: max(cap, CGFloat(SettingsFormLayout.minimumContentHeight))))
        formStack = stack; formScroll = scroll
        content.layoutSubtreeIfNeeded(); resizeDocument()
        window?.setContentSize(NSSize(width: width, height: CGFloat(SettingsFormLayout.contentHeight(fitting: Double(document.frame.height), visibleHeight: Double(visible)))))
        content.layoutSubtreeIfNeeded(); resizeDocument(); scrollToStart()
    }

    private func resizeDocument() {
        guard let stack = formStack, let doc = formScroll?.documentView else { return }
        stack.layoutSubtreeIfNeeded()
        doc.setFrameSize(NSSize(width: CGFloat(SettingsFormLayout.windowWidth), height: max(stack.fittingSize.height, CGFloat(SettingsFormLayout.minimumContentHeight))))
        doc.autoresizingMask = []
        if let scroll = formScroll { scroll.reflectScrolledClipView(scroll.contentView) }
    }

    private func scrollToStart() {
        guard let scroll = formScroll else { return }
        scroll.contentView.scroll(to: .zero)
        scroll.reflectScrolledClipView(scroll.contentView)
    }

    private func anchorTargetView(for source: OnboardingGuide.Source) -> NSView? {
        guard let sid = SettingsFormLayout.SourceID(rawValue: source.rawValue) else { return nil }
        switch SettingsFormLayout.settingsAnchorRow(for: sid) {
        case .source(let id):
            return sourceRows[id]
        case .credential(let kind):
            return credentialRows[kind]
        default:
            return nil
        }
    }

    private func scrollToAnchor(_ source: OnboardingGuide.Source) {
        guard let scroll = formScroll,
              let doc = scroll.documentView,
              let target = anchorTargetView(for: source) else { return }
        formStack?.layoutSubtreeIfNeeded()
        resizeDocument()
        doc.layoutSubtreeIfNeeded()
        let rect = target.convert(target.bounds, to: doc)
        let clip = scroll.contentView
        let originY = SettingsFormLayout.anchorScrollOrigin(
            targetY: Double(rect.minY), targetHeight: Double(rect.height),
            viewportHeight: Double(clip.bounds.height), contentHeight: Double(doc.frame.height))
        let point = NSPoint(x: 0, y: CGFloat(originY))
        if NSWorkspace.shared.accessibilityDisplayShouldReduceMotion {
            clip.scroll(to: point)
            scroll.reflectScrolledClipView(clip)
        } else {
            NSAnimationContext.runAnimationGroup { context in
                context.duration = SettingsFormLayout.anchorScrollDuration
                context.timingFunction = CAMediaTimingFunction(name: .easeInEaseOut)
                clip.animator().setBoundsOrigin(point)
                scroll.reflectScrolledClipView(clip)
            }
        }
        playAnchorHighlight(on: target)
    }

    private func clearAnchorHighlight() {
        guard let view = highlightedAnchorView else { return }
        view.layer?.removeAnimation(forKey: "wane.anchor.highlight")
        view.layer?.backgroundColor = nil
        view.layer?.borderWidth = 0
        highlightedAnchorView = nil
    }

    private func playAnchorHighlight(on view: NSView) {
        clearAnchorHighlight()
        view.wantsLayer = true
        guard let layer = view.layer else { return }
        highlightedAnchorView = view
        layer.cornerRadius = CGFloat(SettingsFormLayout.anchorHighlightCornerRadius)
        let accent = NSColor.controlAccentColor
        let soft = accent.withAlphaComponent(0.14).cgColor
        let faint = accent.withAlphaComponent(0.05).cgColor
        layer.backgroundColor = nil
        layer.borderColor = accent.withAlphaComponent(0.85).cgColor
        layer.borderWidth = 1.5
        let duration = SettingsFormLayout.anchorHighlightDuration
        if NSWorkspace.shared.accessibilityDisplayShouldReduceMotion {
            layer.backgroundColor = soft
            DispatchQueue.main.asyncAfter(deadline: .now() + duration) { [weak self, weak view] in
                guard let self, let view, self.highlightedAnchorView === view else { return }
                self.clearAnchorHighlight()
            }
            return
        }
        let pulse = CAKeyframeAnimation(keyPath: "backgroundColor")
        pulse.values = [soft, soft, faint]
        pulse.keyTimes = [0, 0.75, 1]
        pulse.duration = duration
        pulse.timingFunction = CAMediaTimingFunction(name: .easeOut)
        pulse.fillMode = .forwards
        pulse.isRemovedOnCompletion = false
        layer.add(pulse, forKey: "wane.anchor.highlight")
        DispatchQueue.main.asyncAfter(deadline: .now() + duration) { [weak self, weak view] in
            guard let self, let view, self.highlightedAnchorView === view else { return }
            self.clearAnchorHighlight()
        }
    }
}

// MARK: - 轻量控件与辅助视图

private final class FlippedClipView: NSClipView { override var isFlipped: Bool { true } }
private final class FlippedView: NSView { override var isFlipped: Bool { true } }

private final class GuideCardView: NSStackView {
    override var wantsUpdateLayer: Bool { true }
    override func updateLayer() {
        layer?.cornerRadius = 8; layer?.borderWidth = 1
        layer?.borderColor = NSColor.separatorColor.cgColor
        layer?.backgroundColor = NSColor.controlAccentColor.withAlphaComponent(0.07).cgColor
    }
    override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); needsDisplay = true }
}

private final class SettingsControls {
    let sourceButtons: [SettingsFormLayout.SourceID: (menu: NSButton, detail: NSButton)]
    let service, claudeService, commandcodeService, lowBalance, barWidth, warn, danger, cacheFetch, updateStatus, status: NSTextField
    let showBars, autoUpdate, notifications, notificationsDeplete, notificationsResetRecovery, notificationsAuthExpired, checkButton, applyButton, saveCloseButton, quitButton: NSButton
    let refreshPresetPopup: NSPopUpButton
    let depleteLeadPopup: NSPopUpButton
    let depleteLeadLabel, resetRecoveryHelp: NSTextField

    init(form: ConfigStore.Form, target: AnyObject, applyAction: Selector, saveCloseAction: Selector, quitAction: Selector, checkAction: Selector) {
        var btns: [SettingsFormLayout.SourceID: (NSButton, NSButton)] = [:]
        for s in SettingsFormLayout.SourceID.allCases {
            let p = form.places(for: s)
            btns[s] = (checkbox("菜单栏", on: p.menu), checkbox("详情", on: p.detail))
        }
        sourceButtons = btns
        service = editor(form.keychainService)
        claudeService = editor(form.claudeKeychainService)
        commandcodeService = editor(form.commandcodeKeychainService)
        lowBalance = editor(ConfigStore.formatNumber(form.lowBalanceThreshold))
        showBars = checkbox("显示进度条", on: form.showBars)
        barWidth = editor(ConfigStore.formatNumber(form.barWidth))
        warn = editor(ConfigStore.formatNumber(form.warn))
        danger = editor(ConfigStore.formatNumber(form.danger))
        cacheFetch = editor(ConfigStore.formatNumber(form.cacheFetch))
        cacheFetch.placeholderString = "最低 \(ConfigStore.minimumCacheFetchSeconds) 秒"
        cacheFetch.toolTip = "最低 \(ConfigStore.minimumCacheFetchSeconds) 秒，默认 \(ConfigStore.defaultCacheFetchSeconds) 秒"

        let refreshPresetPopup = NSPopUpButton(frame: .zero, pullsDown: false)
        refreshPresetPopup.controlSize = .small
        refreshPresetPopup.font = .systemFont(ofSize: 12)
        refreshPresetPopup.addItems(withTitles: SettingsFormLayout.refreshPresetTitles)
        switch form.refreshPreset.rawValue {
        case "eco": refreshPresetPopup.selectItem(at: 1)
        case "manual": refreshPresetPopup.selectItem(at: 2)
        default: refreshPresetPopup.selectItem(at: 0)
        }
        self.refreshPresetPopup = refreshPresetPopup
        autoUpdate = checkbox("允许立即安装新版本", on: form.autoUpdate)
        notifications = checkbox(SettingsFormLayout.notificationsEnabledTitle, on: form.notificationsEnabled)
        notificationsDeplete = checkbox(SettingsFormLayout.notificationsDepleteTitle, on: form.notificationsDeplete)
        notificationsResetRecovery = checkbox(SettingsFormLayout.notificationsResetRecoveryTitle, on: form.notificationsResetRecovery)
        notificationsAuthExpired = checkbox(SettingsFormLayout.notificationsAuthExpiredTitle, on: form.notificationsAuthExpired)
        depleteLeadPopup = NSPopUpButton(frame: .zero, pullsDown: false)
        depleteLeadPopup.controlSize = .small
        depleteLeadPopup.font = .systemFont(ofSize: 12)
        depleteLeadPopup.addItems(withTitles: SettingsFormLayout.notificationsDepleteLeadTitles)
        depleteLeadPopup.setAccessibilityLabel("即将耗尽提前提醒时间")
        let leadIndex = ConfigStore.depleteLeadMinutesOptions.firstIndex(of: form.notificationsDepleteLeadMinutes) ?? 1
        depleteLeadPopup.selectItem(at: leadIndex)
        depleteLeadLabel = NSTextField(labelWithString: SettingsFormLayout.notificationsDepleteLeadPrefix)
        depleteLeadLabel.font = .systemFont(ofSize: 12)
        depleteLeadLabel.textColor = .secondaryLabelColor
        resetRecoveryHelp = NSTextField(labelWithString: SettingsFormLayout.notificationsResetRecoveryHelp)
        resetRecoveryHelp.font = .systemFont(ofSize: 12)
        resetRecoveryHelp.textColor = .secondaryLabelColor
        notifications.target = target
        notifications.action = #selector(SettingsWindowController.notificationControlsChanged(_:))
        notificationsDeplete.target = target
        notificationsDeplete.action = #selector(SettingsWindowController.notificationControlsChanged(_:))
        checkButton = NSButton(title: "检查更新", target: target, action: checkAction); checkButton.bezelStyle = .rounded
        updateStatus = wrappingLabel("检查更新后会显示结果。", size: 12, color: .secondaryLabelColor)
        applyButton = NSButton(title: SettingsFormLayout.applyTitle, target: target, action: applyAction); applyButton.bezelStyle = .rounded
        saveCloseButton = NSButton(title: SettingsFormLayout.saveAndCloseTitle, target: target, action: saveCloseAction); saveCloseButton.bezelStyle = .rounded; saveCloseButton.keyEquivalent = "\r"
        quitButton = makeQuitButton(target: target, action: quitAction)
        [applyButton, saveCloseButton, quitButton].forEach(pinRequiredHorizontal)
        status = NSTextField(wrappingLabelWithString: form.cacheFetchClamped ? "网络缓存已按最低 \(ConfigStore.minimumCacheFetchSeconds) 秒读取" : "")
        status.font = .systemFont(ofSize: 12); status.textColor = .secondaryLabelColor
        status.identifier = NSUserInterfaceItemIdentifier("settings.status")
        status.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    }

    func menuButton(_ s: SettingsFormLayout.SourceID) -> NSButton { sourceButtons[s]!.menu }
    func detailButton(_ s: SettingsFormLayout.SourceID) -> NSButton { sourceButtons[s]!.detail }

    func syncNotificationControls() {
        let masterOn = notifications.state == .on
        let depleteOn = masterOn && notificationsDeplete.state == .on
        notificationsDeplete.isEnabled = masterOn
        notificationsResetRecovery.isEnabled = masterOn
        notificationsAuthExpired.isEnabled = masterOn
        depleteLeadPopup.isEnabled = depleteOn
        depleteLeadLabel.textColor = depleteOn ? .secondaryLabelColor : .disabledControlTextColor
        resetRecoveryHelp.textColor = masterOn ? .secondaryLabelColor : .disabledControlTextColor
    }
}

private func makeStack(_ orientation: NSUserInterfaceLayoutOrientation, spacing: CGFloat, alignment: NSLayoutConstraint.Attribute = .leading, views: [NSView] = []) -> NSStackView {
    let s = NSStackView(views: views)
    s.orientation = orientation; s.alignment = alignment; s.spacing = spacing
    return s
}

private func flexSpacer(minWidth: CGFloat? = nil) -> NSView {
    let v = NSView()
    v.setContentHuggingPriority(.defaultLow, for: .horizontal)
    v.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    if let minWidth { v.widthAnchor.constraint(greaterThanOrEqualToConstant: minWidth).isActive = true }
    return v
}

private func pinRequiredHorizontal(_ v: NSView) {
    v.setContentHuggingPriority(.required, for: .horizontal)
    v.setContentCompressionResistancePriority(.required, for: .horizontal)
}

private func makeQuitButton(target: AnyObject, action: Selector) -> NSButton {
    let b = NSButton(title: SettingsFormLayout.quitTitle, target: target, action: action)
    b.bezelStyle = .rounded; b.setAccessibilityLabel(SettingsFormLayout.quitTitle)
    b.identifier = NSUserInterfaceItemIdentifier("settings.quit")
    b.cell?.wraps = false; b.cell?.lineBreakMode = .byClipping
    pinRequiredHorizontal(b)
    return b
}

private func checkbox(_ title: String, on: Bool) -> NSButton {
    let b = NSButton(checkboxWithTitle: title, target: nil, action: nil)
    b.state = on ? .on : .off; b.font = .systemFont(ofSize: 13)
    return b
}

private func editor(_ value: String) -> NSTextField {
    let f = NSTextField(string: value); f.font = .systemFont(ofSize: 13)
    f.translatesAutoresizingMaskIntoConstraints = false; f.widthAnchor.constraint(equalToConstant: 180).isActive = true
    return f
}

private func wrappingLabel(_ text: String, size: CGFloat, color: NSColor, maxWidth: CGFloat = 400) -> NSTextField {
    let l = NSTextField(wrappingLabelWithString: text)
    l.font = .systemFont(ofSize: size); l.textColor = color; l.preferredMaxLayoutWidth = maxWidth
    return l
}

private func sourceRow(_ source: SettingsFormLayout.SourceID, menu: NSButton, detail: NSButton) -> SourceSettingsRow {
    let handle = SourceDragHandleView(source: source)
    let label = NSTextField(labelWithString: source.title); label.font = .systemFont(ofSize: 13)
    label.translatesAutoresizingMaskIntoConstraints = false; label.widthAnchor.constraint(equalToConstant: 110).isActive = true
    let row = SourceSettingsRow(source: source, views: [handle, label, menu, detail])
    row.orientation = .horizontal; row.alignment = .centerY; row.spacing = 8
    handle.row = row
    return row
}

private func labeledRow(_ title: String, _ field: NSView) -> NSStackView {
    let label = NSTextField(labelWithString: title); label.font = .systemFont(ofSize: 13); label.alignment = .right
    label.translatesAutoresizingMaskIntoConstraints = false; label.widthAnchor.constraint(equalToConstant: 176).isActive = true
    return makeStack(.horizontal, spacing: 8, alignment: .centerY, views: [label, field])
}

private func pathRow(_ title: String, _ path: String) -> NSStackView {
    let v = NSTextField(labelWithString: path)
    v.font = .systemFont(ofSize: 11); v.textColor = .secondaryLabelColor
    v.lineBreakMode = .byTruncatingMiddle; v.maximumNumberOfLines = 1
    v.translatesAutoresizingMaskIntoConstraints = false
    v.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    v.widthAnchor.constraint(equalToConstant: 180).isActive = true
    return labeledRow(title, v)
}

// MARK: - 拖拽排序与凭据行

private let sourceOrderPasteboardType = NSPasteboard.PasteboardType("com.sanjings.wane.source-order-row")

private final class SourceSettingsRow: NSStackView {
    let source: SettingsFormLayout.SourceID
    init(source: SettingsFormLayout.SourceID, views: [NSView]) {
        self.source = source
        super.init(frame: .zero)
        views.forEach(addArrangedSubview)
    }
    @available(*, unavailable) required init?(coder: NSCoder) { fatalError() }
}

private final class SourceDragHandleView: NSImageView, NSDraggingSource {
    let source: SettingsFormLayout.SourceID
    weak var row: SourceSettingsRow?

    init(source: SettingsFormLayout.SourceID) {
        self.source = source
        super.init(frame: .zero)
        image = NSImage(systemSymbolName: "line.3.horizontal", accessibilityDescription: "拖动以调整顺序")
        contentTintColor = .tertiaryLabelColor; imageScaling = .scaleProportionallyDown
        translatesAutoresizingMaskIntoConstraints = false
        widthAnchor.constraint(equalToConstant: 16).isActive = true
        heightAnchor.constraint(equalToConstant: 16).isActive = true
        setAccessibilityLabel("拖动以调整顺序"); toolTip = "拖动以调整顺序"
    }
    @available(*, unavailable) required init?(coder: NSCoder) { fatalError() }
    override func resetCursorRects() { addCursorRect(bounds, cursor: .openHand) }

    override func mouseDown(with event: NSEvent) {
        guard let row else { return }
        let pb = NSPasteboardItem(); pb.setString(source.rawValue, forType: sourceOrderPasteboardType)
        let item = NSDraggingItem(pasteboardWriter: pb)
        var img: NSImage?
        if let rep = row.bitmapImageRepForCachingDisplay(in: row.bounds) {
            row.cacheDisplay(in: row.bounds, to: rep)
            let snap = NSImage(size: row.bounds.size); snap.addRepresentation(rep); img = snap
        }
        item.setDraggingFrame(convert(row.bounds, from: row), contents: img)
        beginDraggingSession(with: [item], event: event, source: self)
    }

    func draggingSession(_ session: NSDraggingSession, sourceOperationMaskFor context: NSDraggingContext) -> NSDragOperation {
        context == .withinApplication ? .move : []
    }
}

private final class SourceOrderListView: NSStackView {
    private var rows: [SourceSettingsRow] = []
    private let insertionLine = NSView()
    private var insertionIndex: Int?

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        orientation = .vertical; alignment = .leading; spacing = 8
        registerForDraggedTypes([sourceOrderPasteboardType])
        insertionLine.wantsLayer = true; insertionLine.layer?.backgroundColor = NSColor.controlAccentColor.cgColor; insertionLine.isHidden = true
    }
    @available(*, unavailable) required init?(coder: NSCoder) { fatalError() }
    override var isFlipped: Bool { true }
    var currentOrder: [SettingsFormLayout.SourceID] { rows.map(\.source) }
    func addSourceRow(_ row: SourceSettingsRow) { rows.append(row); addArrangedSubview(row) }

    override func draggingEntered(_ sender: NSDraggingInfo) -> NSDragOperation { updateInsertion(sender); return canAccept(sender) ? .move : [] }
    override func draggingUpdated(_ sender: NSDraggingInfo) -> NSDragOperation { updateInsertion(sender); return canAccept(sender) ? .move : [] }
    override func draggingExited(_ sender: NSDraggingInfo?) { insertionIndex = nil; insertionLine.isHidden = true }
    override func prepareForDragOperation(_ sender: NSDraggingInfo) -> Bool { canAccept(sender) }

    override func performDragOperation(_ sender: NSDraggingInfo) -> Bool {
        defer { insertionIndex = nil; insertionLine.isHidden = true }
        guard canAccept(sender), let id = sender.draggingPasteboard.string(forType: sourceOrderPasteboardType),
              let from = rows.firstIndex(where: { $0.source.rawValue == id }) else { return false }
        var dest = insertionIndex ?? indexFor(sender)
        let moved = rows.remove(at: from)
        if from < dest { dest -= 1 }
        rows.insert(moved, at: min(max(dest, 0), rows.count))
        arrangedSubviews.forEach(removeArrangedSubview)
        rows.forEach(addArrangedSubview)
        return true
    }

    private func canAccept(_ s: NSDraggingInfo) -> Bool { s.draggingPasteboard.availableType(from: [sourceOrderPasteboardType]) != nil }
    private func indexFor(_ s: NSDraggingInfo) -> Int {
        let y = convert(s.draggingLocation, from: nil).y
        return rows.firstIndex { y < $0.frame.midY } ?? rows.count
    }

    private func updateInsertion(_ sender: NSDraggingInfo) {
        guard canAccept(sender) else { insertionIndex = nil; insertionLine.isHidden = true; return }
        let idx = indexFor(sender); insertionIndex = idx
        if insertionLine.superview !== self { addSubview(insertionLine) }
        let y: CGFloat = rows.isEmpty ? 0 : (idx <= 0 ? rows[0].frame.minY : (idx >= rows.count ? rows.last!.frame.maxY : (rows[idx - 1].frame.maxY + rows[idx].frame.minY) / 2))
        insertionLine.frame = NSRect(x: 0, y: y - 1, width: bounds.width, height: 2)
        insertionLine.isHidden = false
    }
}

private final class StatusPillView: NSView {
    var status: SettingsFormLayout.CredentialStatus { didSet { label.stringValue = status.badgeText; needsDisplay = true } }
    private let label: NSTextField

    init(status: SettingsFormLayout.CredentialStatus) {
        self.status = status
        self.label = NSTextField(labelWithString: status.badgeText)
        super.init(frame: .zero)
        wantsLayer = true
        label.font = .systemFont(ofSize: 11, weight: .medium); label.translatesAutoresizingMaskIntoConstraints = false
        pinRequiredHorizontal(label); addSubview(label)
        NSLayoutConstraint.activate([
            label.topAnchor.constraint(equalTo: topAnchor, constant: 2), label.bottomAnchor.constraint(equalTo: bottomAnchor, constant: -2),
            label.leadingAnchor.constraint(equalTo: leadingAnchor, constant: 8), label.trailingAnchor.constraint(equalTo: trailingAnchor, constant: -8),
        ])
    }
    @available(*, unavailable) required init?(coder: NSCoder) { fatalError() }
    override var wantsUpdateLayer: Bool { true }
    override func viewDidChangeEffectiveAppearance() { super.viewDidChangeEffectiveAppearance(); needsDisplay = true }

    override func updateLayer() {
        let dark = effectiveAppearance.bestMatch(from: [.darkAqua, .aqua]) == .darkAqua
        let (bg, fg): (NSColor, NSColor) = {
            switch status {
            case .configured:
                return (NSColor.systemGreen.withAlphaComponent(dark ? 0.18 : 0.12),
                        dark ? NSColor(srgbRed: 0.188, green: 0.820, blue: 0.345, alpha: 1) : NSColor(srgbRed: 0.106, green: 0.498, blue: 0.216, alpha: 1))
            case .missing:
                return (NSColor.secondaryLabelColor.withAlphaComponent(0.12), .secondaryLabelColor)
            case .invalid:
                return (NSColor.systemRed.withAlphaComponent(dark ? 0.18 : 0.12),
                        dark ? NSColor(srgbRed: 1.0, green: 0.541, blue: 0.502, alpha: 1) : NSColor(srgbRed: 0.769, green: 0.102, blue: 0.086, alpha: 1))
            }
        }()
        layer?.backgroundColor = bg.cgColor; layer?.cornerRadius = bounds.height / 2; label.textColor = fg
    }
}

private final class CredentialSettingsRow: NSStackView {
    private let kind: SettingsFormLayout.CredentialKind
    private let pill: StatusPillView
    private let configureButton: NSButton
    private let onConfigure: () -> Void
    private let onTopUp: (() -> Void)?

    init(kind: SettingsFormLayout.CredentialKind, status: SettingsFormLayout.CredentialStatus, onConfigure: @escaping () -> Void, onTopUp: (() -> Void)?) {
        self.kind = kind; self.pill = StatusPillView(status: status)
        self.onConfigure = onConfigure; self.onTopUp = onTopUp
        self.configureButton = NSButton(title: SettingsFormLayout.credentialButtonTitle(for: kind, status: status), target: nil, action: nil)
        super.init(frame: .zero)
        orientation = .horizontal; alignment = .centerY; spacing = 8; translatesAutoresizingMaskIntoConstraints = false
        widthAnchor.constraint(equalToConstant: 400).isActive = true

        let name = NSTextField(labelWithString: kind.title); name.font = .systemFont(ofSize: 13, weight: .medium)
        name.translatesAutoresizingMaskIntoConstraints = false; name.widthAnchor.constraint(equalToConstant: 96).isActive = true
        addArrangedSubview(name)
        pill.setContentHuggingPriority(.required, for: .horizontal); addArrangedSubview(pill)
        addArrangedSubview(flexSpacer())
        if onTopUp != nil {
            let b = NSButton(title: "去充值 ↗", target: self, action: #selector(topUpClicked)); b.bezelStyle = .rounded
            addArrangedSubview(b)
        }
        configureButton.bezelStyle = .rounded; configureButton.target = self; configureButton.action = #selector(configureClicked)
        addArrangedSubview(configureButton)
    }
    @available(*, unavailable) required init?(coder: NSCoder) { fatalError() }

    func update(status: SettingsFormLayout.CredentialStatus) {
        pill.status = status
        configureButton.title = SettingsFormLayout.credentialButtonTitle(for: kind, status: status)
    }
    @objc private func configureClicked() { onConfigure() }
    @objc private func topUpClicked() { onTopUp?() }
}

#if PREVIEW
extension SettingsWindowController {
    static func preview(
        configPath: String,
        guideFocus: OnboardingGuide.Source? = nil,
        codexStatus: String,
        credentialStatuses: [SettingsFormLayout.CredentialKind: SettingsFormLayout.CredentialStatus] = [:],
        firstOpen: Bool = false,
        autoStartPresentation: @escaping () -> AutoStartPresentation = { .statusOnly(.notRegistered) },
        onAutoStartChange: @escaping (Bool) -> AutoStartPresentation = { .statusOnly($0 ? .enabled : .notRegistered) }
    ) -> SettingsWindowController {
        let suite = "wane.preview.onboarding.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        let store = OnboardingGuide.Store(defaults: defaults)
        store.isFinished = !firstOpen; store.hasOpenedSettings = !firstOpen
        let ctrl = SettingsWindowController(
            configPath: configPath, initialGuideSource: guideFocus,
            onSaved: {}, onCheckUpdate: { $0("") },
            credentialStatus: { kind, _ in credentialStatuses[kind] ?? .missing },
            onConfigureCredential: { _, _, done in done(false) },
            codexStatus: codexStatus, recheck: {},
            environmentStatus: { $0 == .codex && codexStatus == "正常" ? .configured : .missing },
            onVerifyAgy: { $0(.notInstalled) }, claudeStatusLineStatus: { SettingsFormLayout.ClaudeStatusLineState(enabled: false, externalModified: false, error: nil) },
            onToggleClaudeStatusLine: { _, done in done(SettingsFormLayout.ClaudeStatusLineState(enabled: false, externalModified: false, error: nil)) },
            onDeleteClaudeKeychain: { _, done in done(true, nil) },
            onQuit: {}, isInstallingUpdate: { false },
            autoStartPresentation: autoStartPresentation, onAutoStartChange: onAutoStartChange, onboardingStore: store)
        defaults.removePersistentDomain(forName: suite)
        return ctrl
    }
}
#endif
