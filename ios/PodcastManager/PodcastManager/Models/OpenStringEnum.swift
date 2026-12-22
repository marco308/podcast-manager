import Foundation

/// A string enum for values the server may add to. A value this build doesn't
/// know decodes as `unknown` instead of failing the whole response, and is
/// sent back exactly as it came (issue #445).
protocol OpenStringEnum: RawRepresentable, Codable, Hashable, Sendable where RawValue == String {
    static var known: [Self] { get }
    static func unknown(_ rawValue: String) -> Self
    /// Never fails, unlike `RawRepresentable`'s own.
    init(rawValue: String)
}

extension OpenStringEnum {
    init(rawValue: String) {
        self = Self.known.first { $0.rawValue == rawValue } ?? .unknown(rawValue)
    }

    init(from decoder: Decoder) throws {
        self.init(rawValue: try decoder.singleValueContainer().decode(String.self))
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        try container.encode(rawValue)
    }

    /// The value in words ("oldest first"). Readable enough for one this
    /// build has no wording for.
    var label: String { rawValue.replacingOccurrences(of: "_", with: " ") }
}

/// What a playlist is for (issue #331, docs/design/sleep-playlists.md).
enum PlaylistKind: OpenStringEnum {
    case standard
    /// Plays only episodes already finished.
    case sleep
    case unknown(String)

    static let known: [Self] = [.standard, .sleep]

    var rawValue: String {
        switch self {
        case .standard: "standard"
        case .sleep: "sleep"
        case .unknown(let value): value
        }
    }
}

/// How the shows' contributions are assembled.
enum Arrangement: OpenStringEnum {
    case byPosition, byDate, shuffle
    case unknown(String)

    static let known: [Self] = [.byPosition, .byDate, .shuffle]

    var rawValue: String {
        switch self {
        case .byPosition: "by_position"
        case .byDate: "by_date"
        case .shuffle: "shuffle"
        case .unknown(let value): value
        }
    }
}

/// Only used when the arrangement is `byDate`.
enum DateDirection: OpenStringEnum {
    case newestFirst, oldestFirst
    case unknown(String)

    static let known: [Self] = [.newestFirst, .oldestFirst]

    var rawValue: String {
        switch self {
        case .newestFirst: "newest_first"
        case .oldestFirst: "oldest_first"
        case .unknown(let value): value
        }
    }
}

/// Which end of a show's episodes to take from.
enum PickFrom: OpenStringEnum {
    case newest, oldest
    /// Sleep playlists only; the server refuses it elsewhere.
    case random
    case unknown(String)

    static let known: [Self] = [.newest, .oldest, .random]

    var rawValue: String {
        switch self {
        case .newest: "newest"
        case .oldest: "oldest"
        case .random: "random"
        case .unknown(let value): value
        }
    }
}
