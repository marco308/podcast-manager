import Foundation

/// The running build's version, read from the bundle so it can't drift from
/// what `project.yml` set.
enum AppVersion {
    /// "1.0 (14)": marketing version and build number.
    static let label: String = {
        let info = Bundle.main.infoDictionary
        let version = info?["CFBundleShortVersionString"] as? String ?? "?"
        let build = info?["CFBundleVersion"] as? String ?? "?"
        return "\(version) (\(build))"
    }()
}
