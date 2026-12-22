import Foundation
import Testing
@testable import PodcastManager

/// The server redirects a failed sign-in to `podcastmanager://auth/callback?error=…`.
struct LoginCallbackTests {
    private func callback(_ query: String) -> LoginCallback {
        LoginCallback(url: URL(string: "podcastmanager://auth/callback\(query)"))
    }

    private let generic = LoginCallback.failed("Sign-in failed. Please try again.")

    @Test func codeIsPassedOn() {
        #expect(callback("?code=abc123") == .code("abc123"))
    }

    @Test func cancellingOnSpotifysPageEndsQuietly() {
        #expect(callback("?error=access_denied") == .cancelled)
    }

    @Test func knownErrorsGetTheirOwnMessage() throws {
        #expect(callback("?error=login_expired") == .failed("The sign-in took too long. Please try again."))
        for code in ["registration_closed", "not_owner"] {
            guard case .failed(let message) = callback("?error=\(code)") else {
                Issue.record("\(code) should fail")
                continue
            }
            #expect(message.hasPrefix("This server belongs to another Spotify account."))
        }
        #expect(callback("?error=login_failed") == generic)
    }

    /// Anyone can open the callback URL, so its text must never be shown.
    @Test func anythingElseIsGenericAndNeverEchoed() {
        #expect(callback("?error=Call%20this%20number") == generic)
        #expect(callback("?error=") == generic)
        #expect(callback("?error") == generic)
        #expect(callback("?code=") == generic)
        #expect(callback("") == generic)
        #expect(LoginCallback(url: nil) == generic)
        // An error wins over a code sent with it.
        #expect(callback("?code=abc&error=login_failed") == generic)
    }
}
