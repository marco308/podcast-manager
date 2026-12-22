import Foundation

struct Playlist: Codable, Identifiable, Hashable {
    let id: Int
    let name: String
    let isEnabled: Bool
    /// Default episodes per podcast: 0 = all unplayed, n >= 1 = at most n.
    let defaultEpisodeLimit: Int
    let defaultPickFrom: PickFrom
    let arrangement: Arrangement
    let dateDirection: DateDirection
    let spotifyPlaylistId: String?
    let lastUpdatedAt: String?
    let createdAt: String
    let podcastCount: Int
    /// Optional: servers before sleep playlists (issue #331) don't send it,
    /// and those playlists are all standard.
    var kind: PlaylistKind? = nil
    /// Outcome of the last build (issue #246): "success", "partial" (written
    /// from incomplete data) or "failed" (left unchanged), with a short
    /// reason. Optional: older servers don't send them.
    var lastRunStatus: String? = nil
    var lastRunError: String? = nil
    var lastRunAt: String? = nil

    /// The last build didn't go cleanly; a successful or unknown one is nil.
    var lastRunProblem: String? {
        switch lastRunStatus {
        case "partial": return "Incomplete"
        case "failed": return "Last update failed"
        default: return nil
        }
    }

    /// A sleep playlist plays only episodes already finished.
    var isSleep: Bool { kind == .sleep }

    /// e.g. "All unplayed", "Latest only · newest", "Up to 3 · oldest".
    var ruleSummary: String {
        episodeRuleSummary(limit: defaultEpisodeLimit, pickFrom: defaultPickFrom, sleep: isSleep)
    }

    /// Public Spotify URL, or nil until the first run has created the playlist.
    var spotifyURL: URL? {
        guard let id = spotifyPlaylistId, !id.isEmpty else { return nil }
        return URL(string: "https://open.spotify.com/playlist/\(id)")
    }

    var arrangementLabel: String {
        switch arrangement {
        case .byPosition: return "Podcast order"
        case .byDate: return "By date, \(dateDirection.label)"
        case .shuffle: return "Shuffled"
        case .unknown: return arrangement.label
        }
    }
}

/// Shared phrasing for playlist defaults and resolved assignment rules. A
/// sleep playlist's episodes are already played, so it says "played".
func episodeRuleSummary(limit: Int, pickFrom: PickFrom, sleep: Bool = false) -> String {
    // The direction is shown even when unlimited: it still sets the order the
    // show's episodes are listened to within its group (matches the web UI).
    return "\(episodeLimitLabel(limit, sleep: sleep)) · \(pickFrom.label)"
}

/// "All unplayed" / "Latest only" / "Up to 3", or the sleep wording
/// ("All played", "Just 1 played", "Up to 10 played").
func episodeLimitLabel(_ limit: Int, sleep: Bool = false) -> String {
    switch (limit, sleep) {
    case (0, false): return "All unplayed"
    case (1, false): return "Latest only"
    case (0, true): return "All played"
    case (1, true): return "Just 1 played"
    case (_, false): return "Up to \(limit)"
    case (_, true): return "Up to \(limit) played"
    }
}

struct PlaylistListResponse: Codable {
    let items: [Playlist]
    let total: Int
}

struct PlaylistRunResponse: Codable {
    let message: String
    let playlistId: Int
    let episodeCount: Int
    /// Disabled playlist left untouched.
    let skipped: Bool?
    /// Playlist was written, but from incomplete data.
    let partial: Bool?
}

struct MessageResponse: Codable {
    let message: String
}

struct PlaylistRunAllResponse: Codable {
    let message: String
    let results: [PlaylistRunResult]
}

struct PlaylistRunResult: Codable, Identifiable {
    let playlistId: Int
    let playlistName: String
    let success: Bool
    let episodeCount: Int?
    let error: String?
    let skipped: Bool?
    let partial: Bool?

    var id: Int { playlistId }
}

/// Everything the playlist form edits; the body of both create (`POST
/// /api/playlists`) and update (`PATCH /api/playlists/{id}`).
struct PlaylistDraft: Encodable, Equatable {
    var name: String
    /// Change it with `setKind(_:)`, which applies the presets that go with it.
    var kind: PlaylistKind = .standard
    /// nil = no link: a new Spotify playlist is created on the first run.
    var spotifyPlaylistId: String?
    var isEnabled: Bool
    var defaultEpisodeLimit: Int
    var defaultPickFrom: PickFrom
    var arrangement: Arrangement
    var dateDirection: DateDirection

    /// Same starting values as the web form's new-playlist defaults.
    static let new = PlaylistDraft(
        name: "",
        spotifyPlaylistId: nil,
        isEnabled: true,
        defaultEpisodeLimit: 0,
        defaultPickFrom: .newest,
        arrangement: .byPosition,
        dateDirection: .oldestFirst
    )

    init(
        name: String, spotifyPlaylistId: String?, isEnabled: Bool, defaultEpisodeLimit: Int,
        defaultPickFrom: PickFrom, arrangement: Arrangement, dateDirection: DateDirection
    ) {
        self.name = name
        self.spotifyPlaylistId = spotifyPlaylistId
        self.isEnabled = isEnabled
        self.defaultEpisodeLimit = defaultEpisodeLimit
        self.defaultPickFrom = defaultPickFrom
        self.arrangement = arrangement
        self.dateDirection = dateDirection
    }

    init(_ playlist: Playlist) {
        self.init(
            name: playlist.name,
            spotifyPlaylistId: playlist.spotifyPlaylistId.flatMap { $0.isEmpty ? nil : $0 },
            isEnabled: playlist.isEnabled,
            defaultEpisodeLimit: playlist.defaultEpisodeLimit,
            defaultPickFrom: playlist.defaultPickFrom,
            arrangement: playlist.arrangement,
            dateDirection: playlist.dateDirection
        )
        kind = playlist.kind ?? .standard
    }

    var isSleep: Bool { kind == .sleep }

    /// Switch kind the way the server and the web form do: becoming a sleep
    /// playlist presets shuffle / random / 10 per show (all still editable);
    /// going back to standard turns a random pick, which only sleep allows,
    /// into newest.
    mutating func setKind(_ newKind: PlaylistKind) {
        guard newKind != kind else { return }
        kind = newKind
        if newKind == .sleep {
            arrangement = .shuffle
            defaultPickFrom = .random
            defaultEpisodeLimit = 10
        } else if defaultPickFrom == .random {
            defaultPickFrom = .newest
        }
    }

    private enum CodingKeys: String, CodingKey {
        case name
        case kind
        case spotifyPlaylistId = "spotify_playlist_id"
        case isEnabled = "is_enabled"
        case defaultEpisodeLimit = "default_episode_limit"
        case defaultPickFrom = "default_pick_from"
        case arrangement
        case dateDirection = "date_direction"
    }

    func encode(to encoder: Encoder) throws {
        var c = encoder.container(keyedBy: CodingKeys.self)
        try c.encode(name, forKey: .name)
        try c.encode(kind, forKey: .kind)
        // Always present: on PATCH, null unlinks and an absent key would
        // leave the old link in place.
        if let spotifyPlaylistId {
            try c.encode(spotifyPlaylistId, forKey: .spotifyPlaylistId)
        } else {
            try c.encodeNil(forKey: .spotifyPlaylistId)
        }
        try c.encode(isEnabled, forKey: .isEnabled)
        try c.encode(defaultEpisodeLimit, forKey: .defaultEpisodeLimit)
        try c.encode(defaultPickFrom, forKey: .defaultPickFrom)
        try c.encode(arrangement, forKey: .arrangement)
        try c.encode(dateDirection, forKey: .dateDirection)
    }
}

/// A Spotify playlist the user owns, offered as a link target (issue #245).
struct SpotifyPlaylistOption: Codable, Identifiable, Hashable {
    let id: String
    let name: String
    let imageUrl: String?
    let itemCount: Int
    /// The managed playlist already linked to it, if any.
    let linkedPlaylistId: Int?
}

struct SpotifyPlaylistListResponse: Codable {
    let items: [SpotifyPlaylistOption]
    let total: Int
    /// The listing stopped at the server's page cap with more left on Spotify.
    let truncated: Bool?
}
