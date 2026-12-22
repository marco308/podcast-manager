import Foundation
import Testing
@testable import PodcastManager

extension StubbedServerTests {
    /// Issue #439: manual runs are started async and polled, with the old
    /// synchronous answer still understood.
    struct AsyncRuns {
        private static let accepted = Data(#"{"run_id": 7, "status": "running", "message": "Updating"}"#.utf8)

        /// A row from `GET /api/jobs/runs/{id}`. `extra` replaces the fields
        /// that are null while it runs.
        private static func run(_ status: String, _ extra: String = "") -> Data {
            Data("""
            {"id": 7, "job_type": "manual_playlist_update", "status": "\(status)", "details": null,
             "started_at": "2026-12-21T10:00:00Z", "completed_at": null, "playlists_attempted": null,
             "playlists_failed": null, "api_calls_used": null\(extra.isEmpty ? "" : ", " + extra)}
            """.utf8)
        }

        private static func result(success: Bool, partial: Bool = false, skipped: Bool = false) -> String {
            """
            {"playlist_id": 1, "playlist_name": "Commute", "success": \(success), "episode_count": 4,
             "error": null, "partial": \(partial), "skipped": \(skipped)}
            """
        }

        /// Accept the run, then answer the polls in order, repeating the last.
        private static func serve(polls: [(Int, Data)]) {
            StubURLProtocol.handler = { request in
                if request.httpMethod == "POST" { return (202, accepted) }
                let polled = StubURLProtocol.requests.filter { $0.httpMethod == "GET" }.count
                return polls[min(polled, polls.count) - 1]
            }
        }

        private static var requestLines: [String] {
            StubURLProtocol.requests.map { "\($0.httpMethod!) \($0.url!.path)" }
        }

        @Test func acceptedRunIsPolledUntilItEnds() async throws {
            try await withSession {
                Self.serve(polls: [
                    (200, Self.run("running")),
                    (200, Self.run("running")),
                    (200, Self.run("success", #""message": "Updated", "results": [\#(Self.result(success: true))]"#)),
                ])

                let response = try await makeClient().runPlaylist(id: 1)

                #expect(response.message == "Updated")
                #expect(response.playlistId == 1)
                #expect(response.episodeCount == 4)
                #expect(Self.requestLines == [
                    "POST /api/playlists/1/run",
                    "GET /api/jobs/runs/7", "GET /api/jobs/runs/7", "GET /api/jobs/runs/7",
                ])
                #expect(StubURLProtocol.requests[0].value(forHTTPHeaderField: "Prefer") == "respond-async")
            }
        }

        @Test func partialAndSkippedRunsAreResultsNotErrors() async throws {
            try await withSession {
                // A partial run is recorded as failed, but the playlist was written.
                Self.serve(polls: [(200, Self.run("failed", """
                "failure_code": "partial", "message": "Updated with warnings",
                "results": [\(Self.result(success: false, partial: true))]
                """))])
                let partial = try await makeClient().runPlaylist(id: 1)
                #expect(partial.partial == true)

                StubURLProtocol.reset()
                Self.serve(polls: [(200, Self.run("success", """
                "message": "Left unchanged", "results": [\(Self.result(success: true, skipped: true))]
                """))])
                let skipped = try await makeClient().runPlaylist(id: 1)
                #expect(skipped.skipped == true)
            }
        }

        @Test func synchronousAnswerFromAnOlderServerIsUsedAsIs() async throws {
            try await withSession {
                StubURLProtocol.handler = { request in
                    request.url?.path == "/api/playlists/run-all"
                        ? (200, Data(#"{"message": "All done", "results": [\#(Self.result(success: true))]}"#.utf8))
                        : (200, Data(#"{"message": "Done", "playlist_id": 1, "episode_count": 9}"#.utf8))
                }

                let one = try await makeClient().runPlaylist(id: 1)
                #expect(one.episodeCount == 9)
                let all = try await makeClient().runAllPlaylists()
                #expect(all.results.count == 1)
                // Nothing was polled, and the wait covers a build that takes minutes.
                #expect(Self.requestLines == ["POST /api/playlists/1/run", "POST /api/playlists/run-all"])
                #expect(StubURLProtocol.requests.allSatisfy { $0.timeoutInterval == 300 })
            }
        }

        @Test func runAllReturnsEveryPlaylistsResult() async throws {
            try await withSession {
                // One playlist failing fails the recorded run, not the call.
                Self.serve(polls: [(200, Self.run("failed", """
                "failure_code": "unknown", "message": "Updated 1 playlists, 1 failed",
                "results": [\(Self.result(success: true)), \(Self.result(success: false))]
                """))])
                let response = try await makeClient().runAllPlaylists()
                #expect(response.message == "Updated 1 playlists, 1 failed")
                #expect(response.results.map(\.success) == [true, false])
            }
        }

        @Test func failedRunThrowsTheServersMessage() async throws {
            try await withSession {
                Self.serve(polls: [(200, Self.run("failed", """
                "failure_code": "unknown", "message": "Failed to update playlist.",
                "results": [\(Self.result(success: false))]
                """))])
                let error = await #expect(throws: APIError.self) { try await makeClient().runPlaylist(id: 1) }
                #expect(error?.localizedDescription == "Failed to update playlist.")

                // A run the server died under has no message or results.
                StubURLProtocol.reset()
                Self.serve(polls: [(200, Self.run("failed", #""failure_code": "interrupted""#))])
                await #expect(throws: APIError.self) { try await makeClient().runPlaylist(id: 1) }
                await #expect(throws: APIError.self) { try await makeClient().runAllPlaylists() }
            }
        }

        @Test(arguments: ["signin_expired", "credentials_unreadable"])
        func unusableSpotifySignInSignsTheUserOut(code: String) async throws {
            try await withSession {
                Self.serve(polls: [(200, Self.run("failed", """
                "failure_code": "\(code)", "message": "Please sign in again.",
                "results": [\(Self.result(success: false))]
                """))])
                let client = makeClient()
                await confirmation(expectedCount: 2) { signedOut in
                    await client.setUnauthorizedHandler { signedOut() }
                    let one = await #expect(throws: APIError.self) { try await client.runPlaylist(id: 1) }
                    #expect(one?.isUnauthorized == true)
                    let all = await #expect(throws: APIError.self) { try await client.runAllPlaylists() }
                    #expect(all?.isUnauthorized == true)
                }
            }
        }

        @Test func busyServerRefusesWithItsReason() async throws {
            try await withSession {
                StubURLProtocol.handler = { _ in (409, Data(#"{"detail": "A playlist update is already running."}"#.utf8)) }
                let error = await #expect(throws: APIError.self) { try await makeClient().runPlaylist(id: 1) }
                guard case .httpError(409, "A playlist update is already running.") = error else {
                    Issue.record("Unexpected error: \(String(describing: error))")
                    return
                }
                #expect(StubURLProtocol.requests.count == 1)
            }
        }

        @Test func aFewFailedPollsDontEndTheWait() async throws {
            try await withSession {
                let done = Self.run("success", #""message": "Updated", "results": [\#(Self.result(success: true))]"#)
                Self.serve(polls: [(502, Data()), (502, Data()), (200, done)])
                let response = try await makeClient().runPlaylist(id: 1)
                #expect(response.message == "Updated")

                // A server that stays away isn't reported as a failed run.
                StubURLProtocol.reset()
                Self.serve(polls: [(502, Data())])
                let error = await #expect(throws: APIError.self) { try await makeClient().runPlaylist(id: 1) }
                guard case .runOutcomeUnknown = error else {
                    Issue.record("Unexpected error: \(String(describing: error))")
                    return
                }
                #expect(StubURLProtocol.requests.count == 6)
            }
        }

        @Test func waitIsBounded() async throws {
            try await withSession {
                Self.serve(polls: [(200, Self.run("running"))])
                let client = makeClient(runPollLimit: .milliseconds(50))
                let error = await #expect(throws: APIError.self) { try await client.runPlaylist(id: 1) }
                guard case .runOutcomeUnknown = error else {
                    Issue.record("Unexpected error: \(String(describing: error))")
                    return
                }
            }
        }

        @Test func cancellingOrLeavingTheSessionStopsThePolling() async throws {
            try await withSession {
                Self.serve(polls: [(200, Self.run("running"))])
                let client = makeClient(runPollLimit: .seconds(60))
                let cancelled = Task { try await client.runPlaylist(id: 1) }
                while StubURLProtocol.requests.count < 3 { try await Task.sleep(for: .milliseconds(5)) }
                cancelled.cancel()
                let error = await #expect(throws: (any Error).self) { try await cancelled.value }
                #expect(error?.isCancellation == true)

                StubURLProtocol.reset()
                Self.serve(polls: [(200, Self.run("running"))])
                let switched = Task { try await client.runPlaylist(id: 1) }
                while StubURLProtocol.requests.count < 3 { try await Task.sleep(for: .milliseconds(5)) }
                KeychainService.save("sess-2", for: .sessionId)
                await #expect(throws: CancellationError.self) { try await switched.value }
            }
        }

        /// Signed out, or locked: a poll without the cookie would get a 401
        /// and sign the user out.
        @Test func neverPollsWithoutASession() async throws {
            try await withSession {
                Self.serve(polls: [(200, Self.run("running"))])
                let client = makeClient(runPollLimit: .seconds(60))
                let run = Task { try await client.runPlaylist(id: 1) }
                while StubURLProtocol.requests.count < 3 { try await Task.sleep(for: .milliseconds(5)) }
                KeychainService.clearAll()
                await #expect(throws: APIError.self) { try await run.value }
                #expect(StubURLProtocol.requests.allSatisfy {
                    $0.value(forHTTPHeaderField: "Cookie") == "session_id=sess-1"
                })
            }
        }
    }

    struct Requests {
        @Test func syncWaitsLongerThanOtherRequests() async throws {
            try await withSession {
                StubURLProtocol.handler = { _ in
                    (200, Data(#"{"message": "ok", "synced": 3, "new": 1, "reconcile_skipped": true}"#.utf8))
                }
                let response = try await makeClient().syncPodcasts()
                #expect(response.reconcileSkipped == true)
                #expect(StubURLProtocol.requests[0].timeoutInterval == 300)
            }
        }

        /// Issue #446.
        @Test func everyRequestNamesTheAppVersion() async throws {
            try await withSession {
                StubURLProtocol.handler = { _ in (200, Data(#"{"message": "ok", "synced": 0, "new": 0}"#.utf8)) }
                _ = try await makeClient().syncPodcasts()
                _ = try? await makeClient().fetchPlaylists()
                let info = try #require(Bundle.main.infoDictionary)
                let version = try #require(info["CFBundleShortVersionString"] as? String)
                let build = try #require(info["CFBundleVersion"] as? String)
                #expect(StubURLProtocol.requests.map { $0.value(forHTTPHeaderField: "X-Client-Version") }
                    == Array(repeating: "ios/\(version) (\(build))", count: 2))
            }
        }

        /// An override this build doesn't know goes back as it came.
        @Test func assignmentOverrideSendsRawValues() async throws {
            try await withSession {
                StubURLProtocol.handler = { _ in
                    (200, Data(#"{"id": 1, "spotify_id": "a", "name": "P"}"#.utf8))
                }
                _ = try await makeClient().updateAssignmentOverride(
                    playlistId: 1, podcastId: 1,
                    override: AssignmentOverride(episodeLimit: nil, pickFrom: .unknown("shortest"))
                )
                let request = StubURLProtocol.requests[0]
                // URLSession hands a URLProtocol the body as a stream.
                let stream = try #require(request.httpBodyStream)
                stream.open()
                defer { stream.close() }
                let json = try JSONSerialization.jsonObject(with: stream) as? [String: Any]
                #expect(json?["pick_from"] as? String == "shortest")
                #expect(json?["episode_limit"] is NSNull)
            }
        }
    }

    /// Issue #440: replacing a value updates the item in place.
    struct Keychain {
        @Test func savingReplacesAnExistingValueAndKeepsItsProtection() throws {
            defer { KeychainService.clearAll() }
            KeychainService.clearAll()
            #expect(KeychainService.get(.csrfToken) == nil)

            #expect(KeychainService.save("one", for: .csrfToken))
            #expect(KeychainService.get(.csrfToken) == "one")
            let created = try attributes(of: .csrfToken)

            #expect(KeychainService.save("two", for: .csrfToken))
            #expect(KeychainService.get(.csrfToken) == "two")
            let updated = try attributes(of: .csrfToken)

            // The same item, not a deleted and re-added one.
            #expect(updated[kSecAttrCreationDate as String] as? Date == created[kSecAttrCreationDate as String] as? Date)
            for item in [created, updated] {
                #expect(item[kSecAttrAccessible as String] as? String
                    == kSecAttrAccessibleWhenUnlockedThisDeviceOnly as String)
            }
            // The other key is untouched.
            #expect(KeychainService.get(.sessionId) == nil)
        }

        private func attributes(of key: KeychainService.Key) throws -> [String: Any] {
            let query: [String: Any] = [
                kSecClass as String: kSecClassGenericPassword,
                kSecAttrAccount as String: key.rawValue,
                kSecReturnAttributes as String: true,
            ]
            var result: AnyObject?
            #expect(SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess)
            return try #require(result as? [String: Any])
        }
    }
}
