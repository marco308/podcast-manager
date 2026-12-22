import Foundation
import Testing
@testable import PodcastManager

extension StubbedServerTests {
    /// Issue #163: a stale CSRF token is refreshed and the request retried once.
    struct CsrfRetry {
        @Test func recoversFromCsrfRejectionByRefreshingTokenAndRetryingOnce() async throws {
            try await StubbedServerTests.withSession(csrfToken: "stale-token") {
                StubURLProtocol.handler = { request in
                    switch (request.httpMethod, request.url?.path) {
                    case ("GET", "/api/auth/csrf-token"):
                        return (200, Data(#"{"csrf_token": "fresh-token"}"#.utf8))
                    case ("POST", "/api/podcasts/sync"):
                        if request.value(forHTTPHeaderField: "X-CSRF-Token") == "fresh-token" {
                            return (200, Data(#"{"message": "ok", "synced": 3, "new": 1}"#.utf8))
                        }
                        return (403, Data(#"{"detail": "CSRF token invalid"}"#.utf8))
                    default:
                        return (404, Data(#"{"detail": "Not found"}"#.utf8))
                    }
                }

                let result = try await StubbedServerTests.makeClient().syncPodcasts()

                #expect(result.synced == 3)
                let requests = StubURLProtocol.requests
                #expect(requests.map { "\($0.httpMethod!) \($0.url!.path)" } == [
                    "POST /api/podcasts/sync",
                    "GET /api/auth/csrf-token",
                    "POST /api/podcasts/sync",
                ])
                #expect(requests[0].value(forHTTPHeaderField: "X-CSRF-Token") == "stale-token")
                #expect(requests[2].value(forHTTPHeaderField: "X-CSRF-Token") == "fresh-token")
                // Every request still carried the session cookie.
                #expect(requests.allSatisfy { $0.value(forHTTPHeaderField: "Cookie") == "session_id=sess-1" })
                // The refreshed token is persisted for subsequent requests.
                #expect(KeychainService.get(.csrfToken) == "fresh-token")
            }
        }

        @Test func givesUpAfterOneRetry() async throws {
            try await StubbedServerTests.withSession(csrfToken: "stale-token") {
                StubURLProtocol.handler = { request in
                    if request.url?.path == "/api/auth/csrf-token" {
                        return (200, Data(#"{"csrf_token": "fresh-token"}"#.utf8))
                    }
                    return (403, Data(#"{"detail": "CSRF token invalid"}"#.utf8))
                }

                await #expect(throws: APIError.self) {
                    _ = try await StubbedServerTests.makeClient().syncPodcasts()
                }
                #expect(StubURLProtocol.requests.count == 3)
            }
        }

        @Test func doesNotRetryNonCsrfForbidden() async throws {
            try await StubbedServerTests.withSession(csrfToken: "stale-token") {
                StubURLProtocol.handler = { _ in
                    (403, Data(#"{"detail": "Not allowed"}"#.utf8))
                }

                await #expect(throws: APIError.self) {
                    _ = try await StubbedServerTests.makeClient().syncPodcasts()
                }
                #expect(StubURLProtocol.requests.count == 1)
            }
        }
    }
}
