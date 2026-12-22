import Foundation
import Testing
@testable import PodcastManager

/// Intercepts every request made through a `URLSession` configured with
/// `protocolClasses = [StubURLProtocol.self]`, records it, and answers from
/// a handler. State lives behind a lock because URLProtocol instances are
/// created on URLSession's private queues.
final class StubURLProtocol: URLProtocol, @unchecked Sendable {
    typealias Handler = @Sendable (URLRequest) -> (Int, Data)

    private static let lock = NSLock()
    nonisolated(unsafe) private static var _handler: Handler?
    nonisolated(unsafe) private static var _requests: [URLRequest] = []

    static var handler: Handler? {
        get { lock.withLock { _handler } }
        set { lock.withLock { _handler = newValue } }
    }

    static var requests: [URLRequest] {
        lock.withLock { _requests }
    }

    static func reset() {
        lock.withLock {
            _handler = nil
            _requests = []
        }
    }

    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }

    override func startLoading() {
        let handler = Self.lock.withLock { () -> Handler? in
            Self._requests.append(request)
            return Self._handler
        }
        guard let handler else {
            client?.urlProtocol(self, didFailWithError: URLError(.unsupportedURL))
            return
        }
        let (status, body) = handler(request)
        let response = HTTPURLResponse(
            url: request.url!,
            statusCode: status,
            httpVersion: "HTTP/1.1",
            headerFields: ["Content-Type": "application/json"]
        )!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }

    override func stopLoading() {}
}

/// Parent of every suite that talks to the stubbed server. Serialized, nested
/// suites included, because the stub, the Keychain and the server URL are
/// process-wide.
@Suite(.serialized)
enum StubbedServerTests {
    static func makeClient(runPollLimit: Duration = .seconds(5)) -> APIClient {
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [StubURLProtocol.self]
        return APIClient(
            session: URLSession(configuration: config),
            runPollInterval: .milliseconds(5),
            runPollLimit: runPollLimit
        )
    }

    /// Point the client at a fake server with a live session. Restores
    /// everything afterwards.
    static func withSession(csrfToken: String = "csrf-1", _ body: () async throws -> Void) async throws {
        let previousURL = UserDefaults.standard.string(forKey: "server_url")
        ServerConfig.save(URL(string: "https://example.test")!)
        KeychainService.save("sess-1", for: .sessionId)
        KeychainService.save(csrfToken, for: .csrfToken)
        defer {
            KeychainService.clearAll()
            StubURLProtocol.reset()
            if let previousURL {
                UserDefaults.standard.set(previousURL, forKey: "server_url")
            } else {
                UserDefaults.standard.removeObject(forKey: "server_url")
            }
        }
        try await body()
    }
}
