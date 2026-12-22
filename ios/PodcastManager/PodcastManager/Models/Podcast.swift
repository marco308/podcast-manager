import Foundation

struct Podcast: Identifiable, Hashable {
    let id: Int
    let spotifyId: String
    let name: String
    let description: String?
    let imageUrl: String?
    let publisher: String?
    let totalEpisodes: Int
    /// nil = not counted yet; the backend fills it in when a playlist build
    /// reads the show's whole catalogue.
    let unplayedEpisodes: Int?
    /// When `unplayedEpisodes` was counted. Limited rules never refresh the
    /// count, so it is only as fresh as this (issue #241). Absent on older
    /// backends, where the count is treated as not counted.
    let unplayedCountedAt: String?
    let isSequential: Bool
    var playlistIds: [Int]
    let position: Int?
    let lastSyncedAt: String?
    let createdAt: String?
    let updatedAt: String?
    /// Resolved per-assignment rule; only present on rows from
    /// `/api/playlists/{id}/podcasts`.
    let rule: AssignmentRule?
    /// The raw per-assignment overrides behind `rule` (nil fields inherit);
    /// only present on rows from `/api/playlists/{id}/podcasts`.
    var override: AssignmentOverride? = nil

    /// Public Spotify URL for the show; opens the Spotify app when installed.
    var spotifyURL: URL? {
        spotifyId.isEmpty ? nil : URL(string: "https://open.spotify.com/show/\(spotifyId)")
    }
}

/// What a build applies to one playlist assignment, and where each part came
/// from (`playlist`, `sequential` or `override`).
struct AssignmentRule: Codable, Hashable {
    let episodeLimit: Int
    let pickFrom: PickFrom
    let episodeLimitSource: String
    let pickFromSource: String

    /// Same phrasing as `Playlist.ruleSummary`.
    var summary: String {
        episodeRuleSummary(limit: episodeLimit, pickFrom: pickFrom)
    }

    /// `summary` with a sleep playlist's "played" wording.
    func summary(sleep: Bool) -> String {
        episodeRuleSummary(limit: episodeLimit, pickFrom: pickFrom, sleep: sleep)
    }

    /// True when either part was set on the assignment itself.
    var isCustom: Bool {
        episodeLimitSource == "override" || pickFromSource == "override"
    }
}

/// What an assignment sets for itself; nil means inherit (the playlist
/// default, or the sequential hint for `pickFrom`).
struct AssignmentOverride: Codable, Hashable {
    var episodeLimit: Int?
    var pickFrom: PickFrom?

    /// Backend bound on `episode_limit` (`EPISODE_LIMIT_MAX`).
    static let episodeLimitMax = 500
}

extension Podcast: Codable {
    // Uses convertFromSnakeCase on the decoder, so keys are camelCase here
    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        id = try c.decode(Int.self, forKey: .id)
        spotifyId = try c.decode(String.self, forKey: .spotifyId)
        name = try c.decode(String.self, forKey: .name)
        description = try c.decodeIfPresent(String.self, forKey: .description)
        imageUrl = try c.decodeIfPresent(String.self, forKey: .imageUrl)
        publisher = try c.decodeIfPresent(String.self, forKey: .publisher)
        totalEpisodes = try c.decodeIfPresent(Int.self, forKey: .totalEpisodes) ?? 0
        unplayedEpisodes = try c.decodeIfPresent(Int.self, forKey: .unplayedEpisodes)
        unplayedCountedAt = try c.decodeIfPresent(String.self, forKey: .unplayedCountedAt)
        isSequential = try c.decodeIfPresent(Bool.self, forKey: .isSequential) ?? false
        playlistIds = try c.decodeIfPresent([Int].self, forKey: .playlistIds) ?? []
        position = try c.decodeIfPresent(Int.self, forKey: .position)
        lastSyncedAt = try c.decodeIfPresent(String.self, forKey: .lastSyncedAt)
        createdAt = try c.decodeIfPresent(String.self, forKey: .createdAt)
        updatedAt = try c.decodeIfPresent(String.self, forKey: .updatedAt)
        rule = try c.decodeIfPresent(AssignmentRule.self, forKey: .rule)
        override = try c.decodeIfPresent(AssignmentOverride.self, forKey: .override)
    }
}

extension Podcast {
    /// A count older than this is shown greyed out rather than as current.
    static let unplayedStaleAfter: TimeInterval = 7 * 24 * 60 * 60

    /// The unplayed count, only when we also know when it was taken.
    var countedUnplayed: (count: Int, countedAt: Date)? {
        guard let count = unplayedEpisodes,
              let raw = unplayedCountedAt,
              // The backend sends microseconds, which ISO8601DateFormatter
              // doesn't reliably parse; the count's age doesn't need them.
              let date = ISO8601DateFormatter().date(
                  from: raw.replacingOccurrences(of: #"\.\d+"#, with: "", options: .regularExpression)
              )
        else { return nil }
        return (count, date)
    }

    /// "3 days ago" for the counted unplayed number.
    static func unplayedAge(_ date: Date, relativeTo now: Date = Date()) -> String {
        let formatter = RelativeDateTimeFormatter()
        formatter.unitsStyle = .abbreviated
        return formatter.localizedString(for: date, relativeTo: now)
    }

    static func isUnplayedStale(_ date: Date, relativeTo now: Date = Date()) -> Bool {
        now.timeIntervalSince(date) >= unplayedStaleAfter
    }
}

struct PodcastListResponse: Codable {
    let items: [Podcast]
    let total: Int
}

struct SyncResponse: Codable {
    let message: String
    let synced: Int
    let new: Int
    /// Gone from the Spotify library, removed after a grace period.
    /// Both absent on older backends.
    let missing: Int?
    let removed: Int?
    /// Spotify returned an incomplete library, so nothing was marked or
    /// removed this time. Absent on older backends.
    var reconcileSkipped: Bool? = nil

    /// What the user is told, with the same warning as the web app when the
    /// counts don't mean what they usually do (issue #440).
    var summary: String {
        var text = "Synced \(synced) podcasts (\(new) new)"
        if let removed, removed > 0 {
            text += ", removed \(removed) unsubscribed"
        }
        if let missing, missing > 0 {
            text += ", \(missing) no longer subscribed"
        }
        if reconcileSkipped == true {
            text += ". Spotify returned an incomplete library, so subscriptions were not checked this time."
        }
        return text
    }
}
