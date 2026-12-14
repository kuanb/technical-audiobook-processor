import AppKit
import LocalAuthentication
import Security
import WebKit

private let keychainService = "com.kuanbutts.technical-audiobook-processor"
private let providerAccounts = ["google", "openai"]
private let sharedAccount = "providers-v1"

private func credentialAction(_ action: String, _ account: String) -> Int32 {
    guard providerAccounts.contains(account) || account == sharedAccount else { return 2 }
    let query: [String: Any] = [
        kSecClass as String: kSecClassGenericPassword,
        kSecAttrService as String: keychainService,
        kSecAttrAccount as String: account
    ]
    let silent = ["exists", "status", "peek"].contains(action)
    var search = query
    if silent {
        // This helper handles one command and exits. Disable interaction for login
        // keychain lookups as well as authentication using a local context.
        guard SecKeychainSetUserInteractionAllowed(false) == errSecSuccess else { return 6 }
        let context = LAContext()
        context.interactionNotAllowed = true
        search[kSecUseAuthenticationContext as String] = context
    }
    var status: OSStatus
    switch action {
    case "exists":
        status = SecItemCopyMatching(search as CFDictionary, nil)
    case "status":
        guard account == sharedAccount else { return 2 }
        search[kSecReturnAttributes as String] = true
        var result: CFTypeRef?
        status = SecItemCopyMatching(search as CFDictionary, &result)
        if status == errSecSuccess {
            guard let attributes = result as? [String: Any],
                  let metadata = attributes[kSecAttrGeneric as String] as? Data else { return 4 }
            FileHandle.standardOutput.write(metadata)
        }
    case "read", "peek":
        search[kSecReturnData as String] = true
        var result: CFTypeRef?
        status = SecItemCopyMatching(search as CFDictionary, &result)
        if status == errSecSuccess, let data = result as? Data {
            FileHandle.standardOutput.write(data)
        }
    case "write":
        let data = FileHandle.standardInput.readDataToEndOfFile()
        guard !data.isEmpty, data.count <= 4096, account == sharedAccount,
              let values = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              values.keys.allSatisfy({ providerAccounts.contains($0) }),
              values.values.allSatisfy({ value in
                  if value is NSNull { return true }
                  guard let key = value as? String else { return false }
                  return !key.isEmpty && key.utf8.count <= 1024 &&
                      key.utf8.allSatisfy { (33...126).contains($0) }
              }),
              let metadata = try? JSONSerialization.data(withJSONObject: values.mapValues({ !($0 is NSNull) }))
        else { return 2 }
        let fields: [String: Any] = [kSecValueData as String: data, kSecAttrGeneric as String: metadata]
        status = SecItemUpdate(query as CFDictionary, fields as CFDictionary)
        if status == errSecItemNotFound {
            var item = query.merging(fields) { _, new in new }
            item[kSecAttrLabel as String] = "Audiobook Studio cloud keys"
            status = SecItemAdd(item as CFDictionary, nil)
        }
    case "delete":
        guard providerAccounts.contains(account) else { return 2 }
        status = SecItemDelete(query as CFDictionary)
    default:
        return 2
    }
    if status == errSecSuccess { return 0 }
    if status == errSecUserCanceled { return 5 }
    if silent && [errSecInteractionNotAllowed, errSecInteractionRequired, errSecAuthFailed].contains(status) {
        return 6
    }
    return status == errSecItemNotFound ? 4 : 1
}

final class Studio: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate, WKDownloadDelegate {
    private var window: NSWindow!
    private var web: WKWebView!
    private var server: Process?
    private var startup: Timer?
    private var sessionDirectory: URL?
    private var studioURL: URL?

    private var defaultWorkspace: URL {
        FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Audiobook Studio", isDirectory: true)
            .appendingPathComponent("Library", isDirectory: true)
    }

    private var workspace: URL {
        if let override = ProcessInfo.processInfo.environment["AUDIOBOOK_DESKTOP_WORKSPACE"] {
            return URL(fileURLWithPath: override, isDirectory: true)
        }
        return UserDefaults.standard.url(forKey: "workspace") ?? defaultWorkspace
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        let configuration = WKWebViewConfiguration()
        configuration.mediaTypesRequiringUserActionForPlayback = .all
        web = WKWebView(frame: .zero, configuration: configuration)
        web.navigationDelegate = self
        web.uiDelegate = self
        window = NSWindow(
            contentRect: NSRect(x: 0, y: 0, width: 1300, height: 850),
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "Audiobook Studio"
        window.minSize = NSSize(width: 760, height: 540)
        let content = NSView()
        window.contentView = content
        web.translatesAutoresizingMaskIntoConstraints = false
        content.addSubview(web)
        NSLayoutConstraint.activate([
            web.leadingAnchor.constraint(equalTo: content.leadingAnchor),
            web.trailingAnchor.constraint(equalTo: content.trailingAnchor),
            web.topAnchor.constraint(equalTo: content.topAnchor),
            web.bottomAnchor.constraint(equalTo: content.bottomAnchor)
        ])
        window.center()
        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)
        configureMenu()
        startServer()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ sender: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ notification: Notification) { stopServer() }

    private func configureMenu() {
        let bar = NSMenu()
        let app = NSMenuItem()
        let appMenu = NSMenu()
        appMenu.addItem(withTitle: "Quit Audiobook Studio", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")
        app.submenu = appMenu
        bar.addItem(app)
        let file = NSMenuItem()
        let fileMenu = NSMenu(title: "File")
        let workspaceItem = fileMenu.addItem(withTitle: "Open Library Folder…", action: #selector(selectWorkspace), keyEquivalent: "o")
        workspaceItem.target = self
        let revealItem = fileMenu.addItem(withTitle: "Show Library in Finder", action: #selector(revealWorkspace), keyEquivalent: "")
        revealItem.target = self
        file.submenu = fileMenu
        bar.addItem(file)

        let edit = NSMenuItem()
        let editMenu = NSMenu(title: "Edit")
        editMenu.addItem(withTitle: "Cut", action: #selector(NSText.cut(_:)), keyEquivalent: "x")
        editMenu.addItem(withTitle: "Copy", action: #selector(NSText.copy(_:)), keyEquivalent: "c")
        editMenu.addItem(withTitle: "Paste", action: #selector(NSText.paste(_:)), keyEquivalent: "v")
        editMenu.addItem(.separator())
        editMenu.addItem(withTitle: "Select All", action: #selector(NSText.selectAll(_:)), keyEquivalent: "a")
        edit.submenu = editMenu
        bar.addItem(edit)

        let view = NSMenuItem()
        let viewMenu = NSMenu(title: "View")
        viewMenu.addItem(withTitle: "Back", action: #selector(goBack), keyEquivalent: "[").target = self
        viewMenu.addItem(withTitle: "Library", action: #selector(goHome), keyEquivalent: "l").target = self
        viewMenu.addItem(withTitle: "Reload", action: #selector(reload), keyEquivalent: "r").target = self
        view.submenu = viewMenu
        bar.addItem(view)
        NSApp.mainMenu = bar
    }

    @objc private func selectWorkspace() {
        let panel = NSOpenPanel()
        panel.message = "Choose the folder that contains your existing audiobook library, or an empty folder for a new library."
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.canCreateDirectories = true
        panel.directoryURL = workspace
        panel.beginSheetModal(for: window) { [weak self] response in
            guard response == .OK, let selected = panel.url, let self = self else { return }
            UserDefaults.standard.set(selected, forKey: "workspace")
            self.startServer()
        }
    }

    @objc private func revealWorkspace() { NSWorkspace.shared.open(workspace) }
    @objc private func goBack() { web.goBack() }
    @objc private func reload() { web.reload() }
    @objc private func goHome() {
        if let url = studioURL { web.load(URLRequest(url: url)) }
    }

    private func stopServer() {
        startup?.invalidate()
        startup = nil
        if let server = server, server.isRunning { server.terminate() }
        server = nil
        if let sessionDirectory = sessionDirectory { try? FileManager.default.removeItem(at: sessionDirectory) }
        sessionDirectory = nil
        studioURL = nil
    }

    private func startServer() {
        stopServer()
        web.loadHTMLString("<p style='font:17px -apple-system;padding:28px'>Opening your library…</p>", baseURL: nil)
        guard let resources = Bundle.main.resourceURL, let launcher = Bundle.main.executableURL else {
            showError("Install the complete Audiobook Studio app bundle.")
            return
        }
        let process = Process()
        let token = UUID().uuidString + UUID().uuidString
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent("audiobook-" + UUID().uuidString, isDirectory: true)
        let ready = folder.appendingPathComponent("port")
        do {
            try FileManager.default.createDirectory(at: workspace, withIntermediateDirectories: true)
            try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: false)
            sessionDirectory = folder
            process.executableURL = resources.appendingPathComponent("studio-server/studio-server")
            process.arguments = ["--workspace", workspace.path, "--ready-file", ready.path]
            var environment = ProcessInfo.processInfo.environment
            environment["AUDIOBOOK_DESKTOP_TOKEN"] = token
            environment["AUDIOBOOK_KEYCHAIN_HELPER"] = launcher.path
            environment["AUDIOBOOK_PDF_OCR_HELPER"] = resources.appendingPathComponent("pdf-ocr").path
            environment["PATH"] = resources.appendingPathComponent("media").path + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin"
            process.environment = environment
            try process.run()
        } catch {
            showError("The studio could not start. Check that the library folder is writable and that the app bundle is complete.")
            return
        }
        server = process
        let deadline = Date().addingTimeInterval(25)
        startup = Timer.scheduledTimer(withTimeInterval: 0.2, repeats: true) { [weak self] timer in
            guard let self = self else { timer.invalidate(); return }
            if let value = try? String(contentsOf: ready, encoding: .ascii), let number = Int(value),
               let root = URL(string: "http://127.0.0.1:\(number)/"),
               let url = URL(string: "http://127.0.0.1:\(number)/desktop/session?token=\(token)") {
                timer.invalidate()
                self.studioURL = root
                self.web.load(URLRequest(url: url))
            } else if !process.isRunning || Date() > deadline {
                timer.invalidate()
                self.showError("The local studio backend did not start. Try opening another library folder.")
            }
        }
    }

    private func showError(_ message: String) {
        web.loadHTMLString("<h1 style='font:24px -apple-system;padding:25px'>Audiobook Studio</h1><p style='font:16px -apple-system;padding:0 25px'>\(message)</p>", baseURL: nil)
    }

    func webView(_ webView: WKWebView, createWebViewWith configuration: WKWebViewConfiguration,
                 for action: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if action.targetFrame == nil { webView.load(action.request) }
        return nil
    }

    func webView(_ webView: WKWebView, runOpenPanelWith parameters: WKOpenPanelParameters,
                 initiatedByFrame frame: WKFrameInfo, completionHandler: @escaping ([URL]?) -> Void) {
        let panel = NSOpenPanel()
        panel.allowsMultipleSelection = parameters.allowsMultipleSelection
        panel.canChooseDirectories = parameters.allowsDirectories
        panel.canChooseFiles = !parameters.allowsDirectories
        panel.beginSheetModal(for: window) { result in
            completionHandler(result == .OK ? panel.urls : nil)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let url = action.request.url,
              url.scheme == "http" || url.scheme == "https" else {
            decisionHandler(.allow)
            return
        }
        if url.host == "127.0.0.1" && url.port == studioURL?.port {
            decisionHandler(.allow)
        } else {
            if action.navigationType == .linkActivated { NSWorkspace.shared.open(url) }
            decisionHandler(.cancel)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        let header = (response.response as? HTTPURLResponse)?.value(forHTTPHeaderField: "Content-Disposition")
        decisionHandler(header?.lowercased().hasPrefix("attachment") == true ? .download : .allow)
    }

    func webView(_ webView: WKWebView, navigationResponse: WKNavigationResponse, didBecome download: WKDownload) {
        download.delegate = self
    }

    func download(_ download: WKDownload, decideDestinationUsing response: URLResponse,
                  suggestedFilename: String, completionHandler: @escaping (URL?) -> Void) {
        let panel = NSSavePanel()
        panel.nameFieldStringValue = suggestedFilename
        panel.beginSheetModal(for: window) { result in completionHandler(result == .OK ? panel.url : nil) }
    }
}

let arguments = CommandLine.arguments
if arguments.count == 4 && arguments[1] == "--credential" {
    exit(credentialAction(arguments[2], arguments[3]))
}
let app = NSApplication.shared
let studio = Studio()
app.delegate = studio
app.setActivationPolicy(.regular)
app.run()
