import Cocoa
import WebKit

// SearchBook — native macOS app
// เปิด WKWebView โหลด Flask server (localhost:8000)
// ถ้า server ยังไม่รัน จะ auto-start จาก .venv แล้วรอ /api/health

let APP_BASE = "/Users/aof/Desktop/LMSTUDIO/SearchBook"
let SERVER_URL = URL(string: "http://127.0.0.1:8000")!
let HEALTH_URL = URL(string: "http://127.0.0.1:8000/api/health")!
let PYTHON = "\(APP_BASE)/.venv/bin/python3"

final class StatusOverlay: NSView {
    let label = NSTextField(labelWithString: "กำลังเริ่ม SearchBook…")
    let spinner = NSProgressIndicator()

    override init(frame frameRect: NSRect) {
        super.init(frame: frameRect)
        wantsLayer = true
        layer?.backgroundColor = NSColor.windowBackgroundColor.cgColor

        label.font = .systemFont(ofSize: 15, weight: .medium)
        label.alignment = .center
        label.translatesAutoresizingMaskIntoConstraints = false

        spinner.style = .spinning
        spinner.controlSize = .regular
        spinner.translatesAutoresizingMaskIntoConstraints = false
        spinner.startAnimation(nil)

        addSubview(label)
        addSubview(spinner)
        NSLayoutConstraint.activate([
            label.centerXAnchor.constraint(equalTo: centerXAnchor),
            label.centerYAnchor.constraint(equalTo: centerYAnchor, constant: -20),
            spinner.centerXAnchor.constraint(equalTo: centerXAnchor),
            spinner.topAnchor.constraint(equalTo: label.bottomAnchor, constant: 14),
        ])
    }

    required init?(coder: NSCoder) { fatalError() }

    func setMessage(_ s: String) { label.stringValue = s }

    func stop() { spinner.stopAnimation(nil) }
}

final class AppDelegate: NSObject, NSApplicationDelegate, WKNavigationDelegate, WKUIDelegate {
    var window: NSWindow!
    var webView: WKWebView!
    var overlay: StatusOverlay!
    var serverProc: Process?
    var reloadTimer: Timer?
    var booted = false

    // MARK: app lifecycle

    func applicationDidFinishLaunching(_ note: Notification) {
        buildMenu()

        let rect = NSRect(x: 0, y: 0, width: 1280, height: 860)
        window = NSWindow(
            contentRect: rect,
            styleMask: [.titled, .closable, .miniaturizable, .resizable],
            backing: .buffered,
            defer: false
        )
        window.title = "SearchBook"
        window.minSize = NSSize(width: 900, height: 600)
        window.center()
        window.isReleasedWhenClosed = false

        let cfg = WKWebViewConfiguration()
        cfg.preferences.setValue(true, forKey: "developerExtrasEnabled")
        webView = WKWebView(frame: rect, configuration: cfg)
        webView.navigationDelegate = self
        webView.uiDelegate = self
        webView.allowsBackForwardNavigationGestures = true
        if #available(macOS 13.3, *) {
            webView.isInspectable = true
        }

        overlay = StatusOverlay(frame: rect)
        overlay.autoresizingMask = [.width, .height]
        overlay.setMessage("กำลังตรวจ server…")

        let container = NSView(frame: rect)
        container.addSubview(webView)
        container.addSubview(overlay)
        webView.frame = rect
        webView.autoresizingMask = [.width, .height]
        window.contentView = container

        window.makeKeyAndOrderFront(nil)
        NSApp.activate(ignoringOtherApps: true)

        boot()
    }

    func applicationShouldTerminateAfterLastWindowClosed(_ app: NSApplication) -> Bool { true }

    func applicationWillTerminate(_ note: Notification) {
        // kill เฉพาะ server ที่ app ตัวเองเริ่ม (ไม่แตะตัวที่ LaunchAgent รันให้)
        if let p = serverProc, p.isRunning {
            p.terminate()
        }
    }

    // MARK: boot flow

    func boot() {
        checkHealth { [weak self] up in
            guard let self else { return }
            if up {
                self.loadApp()
            } else {
                self.overlay.setMessage("กำลังเริ่ม Flask server…")
                self.startServer()
                self.waitForServer(attempts: 30)
            }
        }
    }

    func checkHealth(completion: @escaping (Bool) -> Void) {
        var req = URLRequest(url: HEALTH_URL)
        req.timeoutInterval = 2
        URLSession.shared.dataTask(with: req) { data, resp, _ in
            let code = (resp as? HTTPURLResponse)?.statusCode ?? 0
            let up = code == 200 && data != nil
            DispatchQueue.main.async { completion(up) }
        }.resume()
    }

    func startServer() {
        let proc = Process()
        proc.executableURL = URL(fileURLWithPath: PYTHON)
        proc.arguments = [APP_BASE + "/server.py"]
        proc.currentDirectoryURL = URL(fileURLWithPath: APP_BASE)
        // logs เข้าไฟล์เดียวกับ LaunchAgent pattern (append — ไม่ truncate)
        func fh(_ path: String) -> FileHandle? {
            if !FileManager.default.fileExists(atPath: path) {
                FileManager.default.createFile(atPath: path, contents: nil)
            }
            guard let h = FileHandle(forWritingAtPath: path) else { return nil }
            h.seekToEndOfFile()
            return h
        }
        proc.standardOutput = fh(APP_BASE + "/server.out.log")
        proc.standardError = fh(APP_BASE + "/server.err.log")
        proc.environment = ProcessInfo.processInfo.environment
        do {
            try proc.run()
            serverProc = proc
        } catch {
            overlay.setMessage("❌ เริ่ม server ไม่ได้: \(error.localizedDescription)")
        }
    }

    func waitForServer(attempts: Int) {
        guard attempts > 0 else {
            overlay.setMessage("❌ Server ไม่ขึ้นใน 30 วินาที — เช็ค server.err.log")
            return
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) { [weak self] in
            guard let self else { return }
            self.checkHealth { up in
                if up {
                    self.loadApp()
                } else {
                    self.waitForServer(attempts: attempts - 1)
                }
            }
        }
    }

    func loadApp() {
        booted = true
        webView.load(URLRequest(url: SERVER_URL))
    }

    // MARK: WKNavigationDelegate

    func webView(_ w: WKWebView, didFail nav: WKNavigation!, withError err: Error) {
        guard booted else { return }
        overlay.stop()
        overlay.isHidden = false
        overlay.setMessage("เชื่อมต่อ server ไม่ได้ — กำลัง retry…")
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in
            self?.loadApp()
        }
    }

    func webView(_ w: WKWebView, didFailProvisionalNavigation nav: WKNavigation!, withError err: Error) {
        guard booted else { return }
        overlay.stop()
        overlay.isHidden = false
        overlay.setMessage("เชื่อมต่อ server ไม่ได้ — กำลัง retry…")
        DispatchQueue.main.asyncAfter(deadline: .now() + 2) { [weak self] in
            self?.loadApp()
        }
    }

    func webView(_ w: WKWebView, didFinish nav: WKNavigation!) {
        if !overlay.isHidden {
            overlay.stop()
            overlay.isHidden = true
        }
    }

    // popup window (window.open) — เปิดใน tab เดิม
    func webView(_ webView: WKWebView, createWebViewWith config: WKWebViewConfiguration, for navigationAction: WKNavigationAction, windowFeatures: WKWindowFeatures) -> WKWebView? {
        if let url = navigationAction.request.url {
            webView.load(URLRequest(url: url))
        }
        return nil
    }

    // MARK: menu

    func buildMenu() {
        let mainMenu = NSMenu()

        // App menu
        let appItem = NSMenuItem()
        mainMenu.addItem(appItem)
        let appMenu = NSMenu()
        appItem.submenu = appMenu
        appMenu.addItem(withTitle: "About SearchBook", action: #selector(NSApplication.orderFrontStandardAboutPanel(_:)), keyEquivalent: "")
        appMenu.addItem(.separator())
        appMenu.addItem(withTitle: "Quit SearchBook", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q")

        // File
        let fileItem = NSMenuItem()
        mainMenu.addItem(fileItem)
        let fileMenu = NSMenu(title: "File")
        fileItem.submenu = fileMenu
        fileMenu.addItem(withTitle: "Open in Browser", action: #selector(openInBrowser), keyEquivalent: "o")

        // View
        let viewItem = NSMenuItem()
        mainMenu.addItem(viewItem)
        let viewMenu = NSMenu(title: "View")
        viewItem.submenu = viewMenu
        viewMenu.addItem(withTitle: "Reload", action: #selector(reloadPage), keyEquivalent: "r")

        // Window
        let winItem = NSMenuItem()
        mainMenu.addItem(winItem)
        let winMenu = NSMenu(title: "Window")
        winItem.submenu = winMenu
        winMenu.addItem(withTitle: "Minimize", action: #selector(NSWindow.performMiniaturize(_:)), keyEquivalent: "m")
        winMenu.addItem(withTitle: "Zoom", action: #selector(NSWindow.performZoom(_:)), keyEquivalent: "")
        NSApp.windowsMenu = winMenu

        NSApp.mainMenu = mainMenu
        NSApp.servicesMenu = nil
    }

    @objc func reloadPage() {
        webView.reload()
    }

    @objc func openInBrowser() {
        NSWorkspace.shared.open(SERVER_URL)
    }
}

let app = NSApplication.shared
let delegate = AppDelegate()
app.delegate = delegate
app.setActivationPolicy(.regular)
app.run()
