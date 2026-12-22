import AuthenticationServices
import CryptoKit
import Foundation
import SwiftUI

@Observable
@MainActor
class AuthService {
    var isAuthenticated = false
    var currentUser: User?
    var isLoading = false
    var error: String?
    /// Signed in to the built-in sample library rather than a server
    /// (issue #264). Not persisted: a relaunch returns to the login screen.
    var isDemo = false

    // Must retain these or the auth session gets deallocated
    private var authSession: ASWebAuthenticationSession?
    private var contextProvider: PresentationContextProvider?

    init() {
        isAuthenticated = KeychainService.get(.sessionId) != nil

        // Centralised 401 handling: sessions die routinely (24h server
        // expiry; every web login rotates the phone's session away), and
        // before this only fetchUser noticed — every other screen showed
        // "Session expired" with a useless Retry (issue #171). Any 401 now
        // clears local credentials, so ContentView routes back to the
        // login screen automatically.
        Task {
            await APIClient.shared.setUnauthorizedHandler { [weak self] in
                Task { @MainActor in
                    self?.handleUnauthorized()
                }
            }
        }
    }

    /// The server rejected our session; drop local credentials so the UI
    /// returns to the login screen.
    private func handleUnauthorized() {
        clearLocalSession()
    }

    func login() {
        error = nil
        // PKCE for the exchange code (issue #307): the server only redeems
        // the code from the callback URL together with this verifier, which
        // stays in memory here, so the URL alone is worth nothing to anything
        // else that sees it.
        let pkce = PKCE()
        guard let base = ServerConfig.baseURL,
              var components = URLComponents(string: "\(base.absoluteString)/api/auth/login")
        else {
            error = "Enter your server URL first"
            return
        }
        components.queryItems = [
            URLQueryItem(name: "redirect_scheme", value: "podcastmanager"),
            URLQueryItem(name: "code_challenge", value: pkce.challenge),
        ]
        guard let loginURL = components.url else {
            error = "Enter your server URL first"
            return
        }

        let session = ASWebAuthenticationSession(
            url: loginURL,
            callback: .customScheme("podcastmanager")
        ) { [weak self] callbackURL, error in
            Task { @MainActor in
                guard let self else { return }
                self.authSession = nil
                self.contextProvider = nil
                defer { self.isLoading = false }

                if let error {
                    if (error as NSError).code == ASWebAuthenticationSessionError.canceledLogin.rawValue {
                        return
                    }
                    self.error = error.localizedDescription
                    return
                }

                // Mobile OAuth now returns a single-use exchange code in the
                // callback URL instead of the raw session credentials. Pull
                // the code out of the URL and trade it for real credentials
                // via POST /api/auth/mobile-exchange — credentials then arrive
                // in the JSON body, never in a URL or device log.
                let code: String
                switch LoginCallback(url: callbackURL) {
                case .code(let value):
                    code = value
                case .cancelled:
                    return
                case .failed(let message):
                    self.error = message
                    return
                }

                do {
                    let creds = try await APIClient.shared.exchangeMobileAuthCode(code, codeVerifier: pkce.verifier)

                    // A failed Keychain write must not look like a successful
                    // login — without credentials every request would 401 and
                    // the next launch would sign the user out (issue #163).
                    let storedSession = KeychainService.save(creds.sessionId, for: .sessionId)
                    let storedCsrf = KeychainService.save(creds.csrfToken, for: .csrfToken)
                    guard storedSession, storedCsrf else {
                        KeychainService.clearAll()
                        self.error = "Could not securely store your login. Please try again."
                        return
                    }

                    self.isAuthenticated = true
                    await self.fetchUser()
                } catch {
                    self.error = "Failed to complete login: \(error.localizedDescription)"
                }
            }
        }

        session.prefersEphemeralWebBrowserSession = true

        guard let windowScene = UIApplication.shared.connectedScenes.first as? UIWindowScene,
              let window = windowScene.windows.first(where: { $0.isKeyWindow }) ?? windowScene.windows.first
        else {
            self.error = "Unable to find app window"
            return
        }

        let provider = PresentationContextProvider(window: window)
        self.contextProvider = provider
        self.authSession = session

        session.presentationContextProvider = provider
        isLoading = true
        if !session.start() {
            // Completion handler will never fire; don't strand the button.
            isLoading = false
            authSession = nil
            contextProvider = nil
            self.error = "Unable to start the sign-in session"
        }
    }

    /// Explore the app with sample data: no server, no Spotify account.
    func startDemo() async {
        error = nil
        await APIClient.shared.setDemo(DemoBackend())
        isDemo = true
        isAuthenticated = true
    }

    func fetchUser() async {
        do {
            currentUser = try await APIClient.shared.fetchCurrentUser()
        } catch let apiError as APIError where apiError.isUnauthorized {
            // The session is already dead server-side; just drop local state.
            clearLocalSession()
        } catch {
            self.error = error.localizedDescription
        }
    }

    /// Delete the account on the server, then drop local state.
    ///
    /// Unlike `logout`, a failure throws and leaves the user signed in: the
    /// data is still on the server, so it must not look deleted.
    func deleteAccount() async throws {
        try await APIClient.shared.deleteAccount()
        if isDemo {
            await APIClient.shared.setDemo(nil)
            isDemo = false
        }
        clearLocalSession()
    }

    /// Sign out, invalidating the session on the server first.
    ///
    /// Local state is cleared regardless of the outcome — a network failure
    /// must not strand the user in a signed-in-looking state (issue #148).
    func logout() async {
        if isDemo {
            await APIClient.shared.setDemo(nil)
            isDemo = false
            clearLocalSession()
            return
        }
        do {
            try await APIClient.shared.logout()
        } catch {
            // Best effort: the session may already be expired or the server
            // unreachable. Either way the user asked to sign out.
            print("Server-side logout failed, clearing local session anyway: \(error)")
        }
        clearLocalSession()
    }

    private func clearLocalSession() {
        KeychainService.clearAll()
        isAuthenticated = false
        currentUser = nil
    }
}

/// What the server's sign-in redirect says:
/// `podcastmanager://auth/callback?code=…`, or `?error=…` when it failed.
enum LoginCallback: Equatable {
    case code(String)
    /// The user cancelled on Spotify's page; like closing the sheet, that
    /// needs no message.
    case cancelled
    case failed(String)

    /// Any app or web page can open the callback URL, so its text is never
    /// shown: known error codes pick one of our own messages, and anything
    /// else gets the generic one.
    init(url: URL?) {
        let items = url.flatMap { URLComponents(url: $0, resolvingAgainstBaseURL: false) }?.queryItems ?? []
        func value(_ name: String) -> String? { items.first { $0.name == name }?.value }

        switch value("error") {
        case nil:
            if let code = value("code"), !code.isEmpty {
                self = .code(code)
            } else {
                self = .failed(Self.genericFailure)
            }
        case "access_denied":
            self = .cancelled
        case "login_expired":
            self = .failed("The sign-in took too long. Please try again.")
        case "registration_closed", "not_owner":
            self = .failed("This server belongs to another Spotify account. Sign in with that account, or use your own server.")
        default:
            self = .failed(Self.genericFailure)
        }
    }

    private static let genericFailure = "Sign-in failed. Please try again."
}

/// A PKCE verifier and its S256 challenge (RFC 7636).
struct PKCE {
    let verifier: String
    let challenge: String

    init() {
        var bytes = [UInt8](repeating: 0, count: 32)
        // Fall back to the system generator if SecRandom fails; both are CSPRNGs.
        if SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes) != errSecSuccess {
            bytes = (0..<32).map { _ in UInt8.random(in: .min ... .max) }
        }
        self.init(verifier: Self.base64URL(Data(bytes)))
    }

    init(verifier: String) {
        self.verifier = verifier
        challenge = Self.base64URL(Data(SHA256.hash(data: Data(verifier.utf8))))
    }

    private static func base64URL(_ data: Data) -> String {
        data.base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
    }
}

private class PresentationContextProvider: NSObject, ASWebAuthenticationPresentationContextProviding {
    let window: UIWindow

    init(window: UIWindow) {
        self.window = window
    }

    func presentationAnchor(for session: ASWebAuthenticationSession) -> ASPresentationAnchor {
        window
    }
}
