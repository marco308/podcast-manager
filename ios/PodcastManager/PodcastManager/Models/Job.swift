import Foundation

struct Job: Codable, Identifiable {
    let id: String
    let name: String
    let nextRun: String?
    let lastRun: String?
    /// How the run `lastRun` refers to ended: "success", "failed" (which
    /// covers a run interrupted by a restart) or "running". Only the jobs
    /// that record their runs send it, and older servers never do, so it is
    /// optional and any other value is treated as unknown (issue #246).
    var lastRunStatus: String? = nil
    let type: String
    let isConfigurable: Bool
    /// First run time only; `scheduleTimes` has them all.
    let schedule: JobSchedule?
    /// Every run time, in order. Absent from servers that predate running
    /// the library sync + playlist update more than once a day.
    var scheduleTimes: [JobSchedule]? = nil
    var maxScheduleTimes: Int? = nil
    /// IANA zone the cron times are wall-clock times in (e.g. "Europe/London").
    /// Sent on cron jobs only; absent from servers before #287.
    var scheduleTimezone: String? = nil
    let intervalMinutes: Int?

    /// The icon next to "Last: …". A checkmark only for a run known to have
    /// succeeded; a failed or interrupted run must not look like a good one.
    var lastRunSymbol: String {
        switch lastRunStatus {
        case "success": return "checkmark.circle"
        case "failed": return "exclamationmark.triangle.fill"
        case "running": return "arrow.triangle.2.circlepath"
        default: return "clock.arrow.circlepath"
        }
    }

    var lastRunFailed: Bool { lastRunStatus == "failed" }

    /// Spoken with the icon, which carries the outcome on its own.
    var lastRunAccessibilityLabel: String {
        switch lastRunStatus {
        case "success": return "Last run succeeded"
        case "failed": return "Last run failed"
        case "running": return "Running now"
        default: return "Last run"
        }
    }

    /// The run times, falling back to `schedule` for older servers.
    var runTimes: [JobSchedule] {
        scheduleTimes ?? schedule.map { [$0] } ?? []
    }

    /// "06:00, 18:00", or nil when the job has no run times.
    var runTimesLabel: String? {
        let times = runTimes.map { String(format: "%02d:%02d", $0.hour, $0.minute) }
        return times.isEmpty ? nil : times.joined(separator: ", ")
    }
}

struct JobSchedule: Codable, Hashable {
    let hour: Int
    let minute: Int
}

struct JobsStatusResponse: Codable {
    let jobs: [Job]
}

struct UpdateScheduleRequest: Encodable {
    let times: [JobSchedule]
    /// The first time again, for servers that only understand one.
    let hour: Int
    let minute: Int

    init(times: [JobSchedule]) {
        self.times = times
        self.hour = times.first?.hour ?? 0
        self.minute = times.first?.minute ?? 0
    }
}

struct UpdateScheduleResponse: Codable {
    let message: String
    let nextRun: String
}

/// `202` from a run endpoint asked to `respond-async`: poll `runId`.
struct RunAccepted: Decodable {
    let runId: Int
}

/// The parts of `GET /api/jobs/runs/{id}` needed to wait for a manual run
/// (issue #439).
struct JobRun: Decodable {
    let id: Int
    /// "running" until the run has ended, then "success" or "failed".
    let status: String
    let failureCode: String?
    /// What the synchronous endpoints answer with; only set once a run ended
    /// normally, so an interrupted one has neither.
    let message: String?
    let results: [PlaylistRunResult]?

    /// The stored Spotify sign-in can't be read, or Spotify has expired it.
    /// Only signing in again fixes either.
    var needsSignIn: Bool {
        failureCode == "credentials_unreadable" || failureCode == "signin_expired"
    }
}
