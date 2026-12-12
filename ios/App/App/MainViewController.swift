import Capacitor
import UIKit

/// The web view, plus what WKWebView will not do on its own: `window.print()`, links that open the app, a
/// camera that survives leaving the app (ScannerPlugin.swift), and a swipe from the edge to go back.
class MainViewController: CAPBridgeViewController {
    override open func capacitorDidLoad() {
        webView?.allowsBackForwardNavigationGestures = true
        bridge?.registerPluginInstance(PrintPlugin())
        bridge?.registerPluginInstance(LinkPlugin())
        bridge?.registerPluginInstance(ScannerPlugin())
        bridge?.registerPluginInstance(VersionPlugin())
        bridge?.registerPluginInstance(SwipePlugin())
    }
}

/// Turns the edge swipe on or off. The page turns it off while a form holds unsaved changes, as a swipe
/// would skip the question Back asks (client/src/lib/swipe.ts).
@objc(SwipePlugin)
class SwipePlugin: CAPPlugin, CAPBridgedPlugin {
    let identifier = "SwipePlugin"
    let jsName = "SwipePlugin"
    let pluginMethods: [CAPPluginMethod] = [CAPPluginMethod(name: "set", returnType: CAPPluginReturnPromise)]

    @objc func set(_ call: CAPPluginCall) {
        let on = call.getBool("on") ?? true
        DispatchQueue.main.async {
            self.bridge?.webView?.allowsBackForwardNavigationGestures = on
            call.resolve()
        }
    }
}

/// Says which build of the app this is, read from the binary so it cannot drift
/// (client/src/lib/appVersion.ts).
@objc(VersionPlugin)
class VersionPlugin: CAPPlugin, CAPBridgedPlugin {
    let identifier = "VersionPlugin"
    let jsName = "VersionPlugin"
    let pluginMethods: [CAPPluginMethod] = [CAPPluginMethod(name: "get", returnType: CAPPluginReturnPromise)]

    @objc func get(_ call: CAPPluginCall) {
        let info = Bundle.main.infoDictionary
        call.resolve([
            "version": info?["CFBundleShortVersionString"] as? String ?? "",
            "build": info?["CFBundleVersion"] as? String ?? "",
        ])
    }
}

/// Prints the page as it stands, with its print stylesheet, through the system print sheet.
/// The web client calls it in place of `window.print()` (client/src/lib/share.ts).
/// Rejects when the sheet does not open or the job fails; closing the sheet resolves.
@objc(PrintPlugin)
class PrintPlugin: CAPPlugin, CAPBridgedPlugin {
    let identifier = "PrintPlugin"
    let jsName = "PrintPlugin"
    let pluginMethods: [CAPPluginMethod] = [CAPPluginMethod(name: "print", returnType: CAPPluginReturnPromise)]

    @objc func print(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            guard UIPrintInteractionController.isPrintingAvailable else {
                call.reject("This device cannot print.")
                return
            }
            guard let webView = self.bridge?.webView else {
                call.reject("Cannot print this page.")
                return
            }
            let printer = UIPrintInteractionController.shared
            printer.printFormatter = webView.viewPrintFormatter()
            var settled = false
            let done: UIPrintInteractionController.CompletionHandler = { _, _, error in
                settled = true
                if let error {
                    call.reject("Printing failed: \(error.localizedDescription)", nil, error)
                } else {
                    call.resolve()
                }
            }
            let shown: Bool
            if UIDevice.current.userInterfaceIdiom == .pad {
                let rect = CGRect(x: webView.bounds.midX, y: webView.safeAreaInsets.top, width: 1, height: 1)
                shown = printer.present(from: rect, in: webView, animated: true, completionHandler: done)
            } else {
                shown = printer.present(animated: true, completionHandler: done)
            }
            if !shown, !settled {
                call.reject("The print sheet did not open. Tap Print to try again.")
            }
        }
    }
}

/// Holds the last link the app was opened with until the page takes it (client/src/lib/links.ts).
/// The page asks when it starts, so a link that launches the app waits for it, and again on each
/// `gear:link` event. Capacitor's SceneDelegateProxy posts the link, including one that launched
/// the app, once this plugin is loaded.
@objc(LinkPlugin)
class LinkPlugin: CAPPlugin, CAPBridgedPlugin {
    let identifier = "LinkPlugin"
    let jsName = "LinkPlugin"
    let pluginMethods: [CAPPluginMethod] = [CAPPluginMethod(name: "take", returnType: CAPPluginReturnPromise)]
    private var pending: URL?

    override func load() {
        NotificationCenter.default.addObserver(
            self, selector: #selector(opened(_:)), name: .capacitorOpenUniversalLink, object: nil)
        #if DEBUG
            // The simulator opens https links in Safari, so Debug builds also take
            // geartracker-debug:<link> to try this path (docs/deploy.md).
            NotificationCenter.default.addObserver(
                self, selector: #selector(opened(_:)), name: .capacitorOpenURL, object: nil)
        #endif
    }

    @objc func opened(_ notification: Notification) {
        guard let url = (notification.object as? [String: Any])?["url"] as? URL else { return }
        DispatchQueue.main.async {
            self.pending = Self.unwrap(url)
            self.bridge?.triggerWindowJSEvent(eventName: "gear:link")
        }
    }

    /// In a Debug build, geartracker-debug:<link> stands for <link>.
    private static func unwrap(_ url: URL) -> URL {
        #if DEBUG
            let prefix = "geartracker-debug:"
            if url.absoluteString.hasPrefix(prefix),
                let inner = URL(string: String(url.absoluteString.dropFirst(prefix.count)))
            {
                return inner
            }
        #endif
        return url
    }

    @objc func take(_ call: CAPPluginCall) {
        DispatchQueue.main.async {
            let url = self.pending
            self.pending = nil
            call.resolve(url.map { ["url": $0.absoluteString] } ?? [:])
        }
    }
}
