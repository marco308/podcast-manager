import Foundation

actor APIClient {
    static let shared = APIClient()

    private let session: URLSession
    private let decoder: JSONDecoder

    /// Called whenever any request comes back 401, so auth state can be
    /// cleared centrally instead of every screen handling it (issue #171).
    private var onUnauthorized: (@Sendable () -> Void)?

    /// When set, every call is answered by the in-memory demo instead of the
    /// network (issue #264). Check it first in each public call so no demo
    /// request can reach `makeRequest`.
    private var demo: DemoBackend?

    /// How often an async run is polled, and for how long (issue #439). Same
    /// values as the web client; a run still going after the cap keeps going
    /// on the server.
    private let runPollInterval: Duration
    private let runPollLimit: Duration

    /// Polls in a row that may fail before we stop asking. One dropped
    /// connection, or the app being suspended mid-request, says nothing about
    /// the run itself.
    private static let maxFailedPolls = 5

    /// For the requests the server answers only when the work is done: a
    /// library sync, and a run on a server that predates async runs. The
    /// session's 30 seconds gave up while the server carried on (issue #439).
    /// Matches the bundled nginx's `proxy_read_timeout`.
    private static let longRequestTimeout: TimeInterval = 300

    /// `session` is injectable so tests can stub the network with a
    /// `URLProtocol`, and the poll timing so they needn't wait; production
    /// uses the defaults.
    init(
        session: URLSession? = nil,
        runPollInterval: Duration = .seconds(2),
        runPollLimit: Duration = .seconds(30 * 60)
    ) {
        self.runPollInterval = runPollInterval
        self.runPollLimit = runPollLimit
        if let session {
            self.session = session
        } else {
            let config = URLSessionConfiguration.default
            config.timeoutIntervalForRequest = 30
            self.session = URLSession(configuration: config)
        }

        self.decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
    }

    /// Register the handler invoked on any 401 response.
    func setUnauthorizedHandler(_ handler: @escaping @Sendable () -> Void) {
        onUnauthorized = handler
    }

    /// Turn demo mode on (with a fresh sample library) or off.
    func setDemo(_ backend: DemoBackend?) {
        demo = backend
    }

    // MARK: - Auth

    func fetchCurrentUser() async throws -> User {
        if let demo { return await demo.currentUser() }
        return try await get("/api/auth/me")
    }

    /// Trade a one-time mobile-flow `code` for real session credentials.
    ///
    /// The OAuth callback no longer returns `session_id`/`csrf_token` in the
    /// URL — it returns an opaque `code` that we POST here. The backend
    /// responds with the real credentials in the JSON body, which never
    /// travel through any URL or device log.
    ///
    /// `codeVerifier` is the PKCE verifier whose challenge went to
    /// `/api/auth/login`; the server refuses the code without it (issue #307).
    func exchangeMobileAuthCode(_ code: String, codeVerifier: String) async throws -> MobileExchangeResponse {
        try await post("/api/auth/mobile-exchange", body: ["code": code, "code_verifier": codeVerifier])
    }

    /// Invalidate the session server-side.
    ///
    /// Clearing the Keychain alone left the `Session` row valid for its full
    /// 24-hour lifetime, so a captured `session_id` kept working after the
    /// user signed out (issue #148).
    func logout() async throws {
        let _: MessageResponse = try await post("/api/auth/logout")
    }

    /// Delete the account and everything the server stores for it (issue
    /// #266, App Store Guideline 5.1.1(v)). Spotify playlists are left alone.
    func deleteAccount() async throws {
        if let demo { return await demo.deleteAccount() }
        let _: MessageResponse = try await delete("/api/auth/me")
    }

    /// Ask the server for the CSRF token bound to the current session and
    /// persist it. Used to recover from a 403 CSRF rejection without
    /// forcing a re-login (the web client does the same via
    /// `/api/auth/csrf-token`).
    private func refreshCsrfToken() async throws -> String {
        let response: CsrfTokenResponse = try await get("/api/auth/csrf-token")
        // A failed Keychain write is already logged by `save`; the fresh
        // token is still usable for this retry, so don't fail here.
        KeychainService.save(response.csrfToken, for: .csrfToken)
        return response.csrfToken
    }

    // MARK: - Podcasts

    func fetchPodcasts(limit: Int = 50, offset: Int = 0) async throws -> PodcastListResponse {
        if let demo { return await demo.fetchPodcasts(limit: limit, offset: offset) }
        return try await get("/api/podcasts?limit=\(limit)&offset=\(offset)")
    }

    /// Fetch every podcast, paging past the backend's 100-item cap.
    ///
    /// A single page silently dropped everything beyond the first 50/100
    /// shows (issue #170). Loops until we've collected `total` items,
    /// bailing out early if the server returns a short or empty page so a
    /// stale `total` can't spin us forever.
    func fetchAllPodcasts() async throws -> [Podcast] {
        let pageSize = 100  // backend maximum (le=100)
        var items: [Podcast] = []
        var offset = 0

        while true {
            let page = try await fetchPodcasts(limit: pageSize, offset: offset)
            items.append(contentsOf: page.items)
            if items.count >= page.total || page.items.count < pageSize {
                break
            }
            offset += pageSize
        }

        return items
    }

    func syncPodcasts() async throws -> SyncResponse {
        if let demo { return await demo.syncPodcasts() }
        // No async version of this one, so wait for it (issue #439).
        var request = try makeRequest(path: "/api/podcasts/sync", method: "POST")
        request.timeoutInterval = Self.longRequestTimeout
        return try await execute(request)
    }

    func updatePodcast(id: Int, isSequential: Bool) async throws -> Podcast {
        if let demo { return try await demo.updatePodcast(id: id, isSequential: isSequential) }
        return try await patch("/api/podcasts/\(id)", body: ["is_sequential": isSequential])
    }

    // MARK: - Playlists

    func fetchPlaylists() async throws -> PlaylistListResponse {
        if let demo { return await demo.fetchPlaylists() }
        return try await get("/api/playlists")
    }

    func createPlaylist(_ draft: PlaylistDraft) async throws -> Playlist {
        if let demo { return try await demo.createPlaylist(draft) }
        return try await post("/api/playlists", body: draft)
    }

    /// Sends every field. An unchanged name is not pushed to Spotify, and a
    /// nil `spotifyPlaylistId` unlinks (the Spotify playlist is left alone).
    func updatePlaylist(id: Int, draft: PlaylistDraft) async throws -> Playlist {
        if let demo { return try await demo.updatePlaylist(id: id, draft: draft) }
        return try await patch("/api/playlists/\(id)", body: draft)
    }

    /// `removeFromSpotify` also deletes (unfollows) the linked Spotify
    /// playlist; a Spotify failure then leaves everything as it was.
    func deletePlaylist(id: Int, removeFromSpotify: Bool) async throws -> MessageResponse {
        if let demo { return try await demo.deletePlaylist(id: id, removeFromSpotify: removeFromSpotify) }
        let query = removeFromSpotify ? "?remove_from_spotify=true" : ""
        return try await delete("/api/playlists/\(id)\(query)")
    }

    /// The user's own Spotify playlists, for the link picker.
    func fetchSpotifyPlaylists() async throws -> SpotifyPlaylistListResponse {
        if let demo { return await demo.spotifyPlaylists() }
        return try await get("/api/playlists/spotify-playlists")
    }

    /// Run one playlist and wait for its result. Returns for an update, a
    /// partial update and a skip, as the synchronous endpoint does; throws if
    /// nothing was written.
    func runPlaylist(id: Int) async throws -> PlaylistRunResponse {
        if let demo { return try await demo.runPlaylist(id: id) }
        switch try await startRun("/api/playlists/\(id)/run", as: PlaylistRunResponse.self) {
        case .answered(let response):
            return response
        case .finished(let run):
            guard let result = run.results?.first, result.success || result.partial == true else {
                throw APIError.runFailed(run.message)
            }
            return PlaylistRunResponse(
                message: run.message ?? "Playlist '\(result.playlistName)' updated",
                playlistId: result.playlistId,
                episodeCount: result.episodeCount ?? 0,
                skipped: result.skipped,
                partial: result.partial
            )
        }
    }

    func runAllPlaylists() async throws -> PlaylistRunAllResponse {
        if let demo { return await demo.runAllPlaylists() }
        switch try await startRun("/api/playlists/run-all", as: PlaylistRunAllResponse.self) {
        case .answered(let response):
            return response
        case .finished(let run):
            // Playlists that failed are in the results, and counted in the
            // message; no results at all means the run itself fell over.
            guard let results = run.results else { throw APIError.runFailed(run.message) }
            return PlaylistRunAllResponse(message: run.message ?? "Playlists updated", results: results)
        }
    }

    private enum RunOutcome<Response> {
        /// The server predates async runs and answered with the result itself.
        case answered(Response)
        case finished(JobRun)
    }

    /// Start a manual run and wait for it to end (issue #439).
    ///
    /// `Prefer: respond-async` makes the server answer 202 with a run id at
    /// once, and the run is then polled (issue #242), so a build that takes
    /// minutes no longer looks like a timeout. A server that predates async
    /// runs ignores the header and answers 200 when the build is done.
    private func startRun<Response: Decodable>(
        _ path: String, as type: Response.Type
    ) async throws -> RunOutcome<Response> {
        let sessionId = KeychainService.get(.sessionId)
        var request = try makeRequest(path: path, method: "POST")
        request.setValue("respond-async", forHTTPHeaderField: "Prefer")
        request.timeoutInterval = Self.longRequestTimeout

        let (data, response) = try await send(request)
        guard response.statusCode == 202 else {
            return .answered(try decoder.decode(Response.self, from: data))
        }

        let accepted = try decoder.decode(RunAccepted.self, from: data)
        let run = try await waitForRun(id: accepted.runId, sessionId: sessionId)
        if run.needsSignIn {
            // The request was answered long ago, so the server couldn't send
            // the 401 a synchronous run gets. Do what a 401 does.
            onUnauthorized?()
            throw APIError.unauthorized
        }
        return .finished(run)
    }

    /// Poll a run until it has ended. Cancelling the task stops the polling
    /// (the run carries on); so does leaving the session it was started in, or
    /// a late poll's 401 would end the session or demo the user moved on to.
    private func waitForRun(id: Int, sessionId: String?) async throws -> JobRun {
        let clock = ContinuousClock()
        let deadline = clock.now + runPollLimit
        var failedPolls = 0
        while true {
            let currentSession = KeychainService.get(.sessionId)
            guard demo == nil, currentSession == nil || currentSession == sessionId else { throw CancellationError() }
            do {
                // Signed out, or the phone is locked and the Keychain with it.
                // Asking without the cookie would get a 401, which signs the
                // user out, so count it as a failed poll instead.
                if currentSession == nil { throw URLError(.userAuthenticationRequired) }
                let run: JobRun = try await get("/api/jobs/runs/\(id)")
                if run.status != "running" { return run }
                failedPolls = 0
            } catch where Self.mayPassOnRetry(error) {
                failedPolls += 1
                if failedPolls >= Self.maxFailedPolls { throw APIError.runOutcomeUnknown }
            }
            if clock.now >= deadline { throw APIError.runOutcomeUnknown }
            try await Task.sleep(for: runPollInterval)
        }
    }

    /// Whether a failed poll is worth repeating: the network or the server
    /// had a bad moment, rather than refusing the request.
    private static func mayPassOnRetry(_ error: Error) -> Bool {
        if error.isCancellation { return false }
        if case APIError.httpError(let code, _) = error { return code == 429 || code >= 500 }
        return error is URLError
    }

    // MARK: - Playlist Podcasts

    func fetchPlaylistPodcasts(playlistId: Int) async throws -> PodcastListResponse {
        if let demo { return try await demo.fetchPlaylistPodcasts(playlistId: playlistId) }
        return try await get("/api/playlists/\(playlistId)/podcasts")
    }

    func addPodcastsToPlaylist(playlistId: Int, podcastIds: [Int]) async throws -> MessageResponse {
        if let demo { return try await demo.addPodcasts(playlistId: playlistId, podcastIds: podcastIds) }
        let body = ["podcast_ids": podcastIds]
        return try await post("/api/playlists/\(playlistId)/podcasts", body: body)
    }

    func removePodcastFromPlaylist(playlistId: Int, podcastId: Int) async throws -> MessageResponse {
        if let demo { return try await demo.removePodcast(playlistId: playlistId, podcastId: podcastId) }
        return try await delete("/api/playlists/\(playlistId)/podcasts/\(podcastId)")
    }

    /// Replace both per-assignment overrides; nil clears one back to
    /// inheriting. Returns the row with its newly resolved `rule`.
    func updateAssignmentOverride(
        playlistId: Int,
        podcastId: Int,
        override: AssignmentOverride
    ) async throws -> Podcast {
        if let demo {
            return try await demo.updateAssignment(playlistId: playlistId, podcastId: podcastId, override: override)
        }
        // Both keys always sent: the backend treats present-and-null as
        // "clear" and an absent key as "leave alone".
        let body: [String: Any] = [
            "episode_limit": override.episodeLimit.map { $0 as Any } ?? NSNull(),
            "pick_from": override.pickFrom.map { $0.rawValue as Any } ?? NSNull(),
        ]
        return try await patch("/api/playlists/\(playlistId)/podcasts/\(podcastId)", body: body)
    }

    /// Set the playlist's podcast order. `podcastIds` must list every podcast
    /// in the playlist exactly once; the backend refuses anything else (400).
    func reorderPlaylistPodcasts(playlistId: Int, podcastIds: [Int]) async throws -> MessageResponse {
        if let demo { return try await demo.reorderPodcasts(playlistId: playlistId, podcastIds: podcastIds) }
        let body = ["podcast_ids": podcastIds]
        return try await put("/api/playlists/\(playlistId)/podcasts/reorder", body: body)
    }

    // MARK: - Jobs

    func fetchJobsStatus() async throws -> JobsStatusResponse {
        if let demo { return await demo.jobsStatus() }
        return try await get("/api/jobs/status")
    }

    func updateJobSchedule(times: [JobSchedule]) async throws -> UpdateScheduleResponse {
        if let demo { return await demo.updateSchedule(times: times) }
        return try await put("/api/jobs/schedule", body: UpdateScheduleRequest(times: times))
    }

    // MARK: - HTTP Methods

    private func get<T: Decodable>(_ path: String) async throws -> T {
        let request = try makeRequest(path: path, method: "GET")
        return try await execute(request)
    }

    private func post<T: Decodable>(_ path: String) async throws -> T {
        let request = try makeRequest(path: path, method: "POST")
        return try await execute(request)
    }

    private func post<T: Decodable, B: Encodable>(_ path: String, body: B) async throws -> T {
        var request = try makeRequest(path: path, method: "POST")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(body)
        return try await execute(request)
    }

    private func put<T: Decodable, B: Encodable>(_ path: String, body: B) async throws -> T {
        var request = try makeRequest(path: path, method: "PUT")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(body)
        return try await execute(request)
    }

    private func patch<T: Decodable, B: Encodable>(_ path: String, body: B) async throws -> T {
        var request = try makeRequest(path: path, method: "PATCH")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONEncoder().encode(body)
        return try await execute(request)
    }

    private func patch<T: Decodable>(_ path: String, body: [String: Any]) async throws -> T {
        var request = try makeRequest(path: path, method: "PATCH")
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.httpBody = try JSONSerialization.data(withJSONObject: body)
        return try await execute(request)
    }

    private func delete<T: Decodable>(_ path: String) async throws -> T {
        let request = try makeRequest(path: path, method: "DELETE")
        return try await execute(request)
    }

    private func makeRequest(path: String, method: String) throws -> URLRequest {
        guard let base = ServerConfig.baseURL else {
            throw APIError.serverNotConfigured
        }
        guard let url = URL(string: "\(base.absoluteString)\(path)") else {
            throw APIError.invalidURL
        }

        var request = URLRequest(url: url)
        request.httpMethod = method
        request.setValue("application/json", forHTTPHeaderField: "Accept")
        // Lets the server see which app versions are still in use, so its
        // code for old ones can be removed in time (issue #446).
        request.setValue("ios/\(AppVersion.label)", forHTTPHeaderField: "X-Client-Version")

        // Add session cookie
        if let sessionId = KeychainService.get(.sessionId) {
            request.setValue("session_id=\(sessionId)", forHTTPHeaderField: "Cookie")
        }

        // Add CSRF token for state-changing requests
        if method != "GET", let csrfToken = KeychainService.get(.csrfToken) {
            request.setValue(csrfToken, forHTTPHeaderField: "X-CSRF-Token")
        }

        return request
    }

    private func execute<T: Decodable>(_ request: URLRequest) async throws -> T {
        let (data, _) = try await send(request)
        return try decoder.decode(T.self, from: data)
    }

    /// Send a request and return any 2xx answer; everything else throws.
    private func send(_ request: URLRequest, isCsrfRetry: Bool = false) async throws -> (Data, HTTPURLResponse) {
        let (data, response) = try await session.data(for: request)

        guard let httpResponse = response as? HTTPURLResponse else {
            throw APIError.invalidResponse
        }

        if httpResponse.statusCode == 401 {
            onUnauthorized?()
            throw APIError.unauthorized
        }

        guard 200..<300 ~= httpResponse.statusCode else {
            if httpResponse.statusCode == 429 {
                throw APIError.httpError(429, "Rate limited — try again in a few minutes")
            }
            let detail = try? decoder.decode(ErrorResponse.self, from: data)
            let message = detail?.message ?? "Unknown error"

            // A 403 whose detail mentions CSRF means the session is alive but
            // our stored token doesn't match it (lost or stale Keychain
            // entry, header stripped in transit). Mirror the web client:
            // fetch the session's current token and retry exactly once
            // (issue #163). GETs never carry a token, so only mutations
            // qualify, and the recovery GET itself can't loop back here.
            if httpResponse.statusCode == 403,
               !isCsrfRetry,
               request.httpMethod != "GET",
               message.localizedCaseInsensitiveContains("csrf"),
               let freshToken = try? await refreshCsrfToken()
            {
                var retry = request
                retry.setValue(freshToken, forHTTPHeaderField: "X-CSRF-Token")
                return try await send(retry, isCsrfRetry: true)
            }

            throw APIError.httpError(httpResponse.statusCode, message)
        }

        return (data, httpResponse)
    }
}

enum APIError: LocalizedError {
    case serverNotConfigured
    case invalidURL
    case invalidResponse
    case unauthorized
    case httpError(Int, String)
    /// An async run ended without updating anything; the server's reason, if
    /// it gave one (issue #439).
    case runFailed(String?)
    /// We stopped waiting for a run that may well still succeed.
    case runOutcomeUnknown

    var isUnauthorized: Bool {
        if case .unauthorized = self { return true }
        return false
    }

    var errorDescription: String? {
        switch self {
        case .serverNotConfigured:
            return "No server configured. Enter your server URL on the login screen."
        case .invalidURL:
            return "Invalid URL"
        case .invalidResponse:
            return "Invalid server response"
        case .unauthorized:
            return "Session expired. Please log in again."
        case .httpError(let code, let message):
            return "Error \(code): \(message)"
        case .runFailed(let message):
            return message ?? "The update didn't finish. Check Run History in the web app for details."
        case .runOutcomeUnknown:
            return "The update may still be running on the server. Refresh later to see how it went."
        }
    }
}

extension Error {
    /// The task was cancelled (a screen closed, a refresh was superseded), so
    /// there is nothing to tell the user.
    var isCancellation: Bool {
        self is CancellationError || (self as? URLError)?.code == .cancelled
    }
}

/// FastAPI's error envelope.
///
/// `detail` is a plain string for `HTTPException`, but an **array** of
/// `{loc, msg, type}` objects for 422 validation errors. Decoding it as a
/// bare `String` meant every validation error decoded to nil and surfaced as
/// "Unknown error" (issue #163). slowapi rate-limit responses use an
/// `{"error": ...}` envelope instead, so that key is the fallback.
private struct ErrorResponse: Decodable {
    let message: String

    private struct ValidationError: Decodable {
        let msg: String
    }

    init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)

        if let text = try? container.decode(String.self, forKey: .detail) {
            message = text
            return
        }

        if let errors = try? container.decode([ValidationError].self, forKey: .detail) {
            message = errors.map(\.msg).joined(separator: "; ")
            return
        }

        message = try container.decode(String.self, forKey: .error)
    }

    private enum CodingKeys: String, CodingKey {
        case detail
        case error
    }
}
