import Foundation
import Testing
@testable import PodcastManager

/// Issue #445: values from a server newer than this build must decode, show
/// as something sensible and go back unchanged.
struct OpenStringEnumTests {
    private func decodePlaylist(
        kind: String, arrangement: String, direction: String, pickFrom: String
    ) throws -> Playlist {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(Playlist.self, from: Data("""
        {"id": 1, "name": "P", "is_enabled": true, "default_episode_limit": 3,
         "default_pick_from": "\(pickFrom)", "arrangement": "\(arrangement)", "date_direction": "\(direction)",
         "spotify_playlist_id": null, "last_updated_at": null, "created_at": "2026-12-21T00:00:00",
         "podcast_count": 0, "kind": "\(kind)"}
        """.utf8))
    }

    private func encoded(_ draft: PlaylistDraft) throws -> [String: Any] {
        try #require(JSONSerialization.jsonObject(with: JSONEncoder().encode(draft)) as? [String: Any])
    }

    @Test func unknownValuesRoundTripUnchanged() throws {
        let playlist = try decodePlaylist(
            kind: "workout", arrangement: "by_mood", direction: "longest_first", pickFrom: "shortest"
        )
        #expect(playlist.kind == .unknown("workout"))
        #expect(playlist.isSleep == false)
        #expect(playlist.arrangementLabel == "by mood")
        #expect(playlist.ruleSummary == "Up to 3 · shortest")

        // Saving another setting must not rewrite the ones we don't know.
        var draft = PlaylistDraft(playlist)
        draft.name = "Renamed"
        let json = try encoded(draft)
        #expect(json["kind"] as? String == "workout")
        #expect(json["arrangement"] as? String == "by_mood")
        #expect(json["date_direction"] as? String == "longest_first")
        #expect(json["default_pick_from"] as? String == "shortest")
    }

    @Test func knownValuesKeepTheirWireNames() throws {
        for kind in PlaylistKind.known {
            for arrangement in Arrangement.known {
                for direction in DateDirection.known {
                    for pick in PickFrom.known {
                        let playlist = try decodePlaylist(
                            kind: kind.rawValue, arrangement: arrangement.rawValue,
                            direction: direction.rawValue, pickFrom: pick.rawValue
                        )
                        #expect(playlist.kind == kind)
                        #expect(playlist.arrangement == arrangement)
                        #expect(playlist.dateDirection == direction)
                        #expect(playlist.defaultPickFrom == pick)
                    }
                }
            }
        }
        #expect(PlaylistKind.known.map(\.rawValue) == ["standard", "sleep"])
        #expect(Arrangement.known.map(\.rawValue) == ["by_position", "by_date", "shuffle"])
        #expect(DateDirection.known.map(\.rawValue) == ["newest_first", "oldest_first"])
        #expect(PickFrom.known.map(\.rawValue) == ["newest", "oldest", "random"])
    }
}

/// Issue #440: a sync that couldn't check subscriptions says so.
@Test func syncSummaryWarnsWhenReconcileWasSkipped() throws {
    func summary(_ extra: String) throws -> String {
        let decoder = JSONDecoder()
        decoder.keyDecodingStrategy = .convertFromSnakeCase
        return try decoder.decode(
            SyncResponse.self, from: Data(#"{"message": "ok", "synced": 5, "new": 1\#(extra)}"#.utf8)
        ).summary
    }
    #expect(try summary("") == "Synced 5 podcasts (1 new)")
    #expect(try summary(#", "missing": 2, "removed": 1, "reconcile_skipped": false"#)
        == "Synced 5 podcasts (1 new), removed 1 unsubscribed, 2 no longer subscribed")
    #expect(try summary(#", "missing": 0, "removed": 0, "reconcile_skipped": true"#)
        .contains("subscriptions were not checked"))
}
