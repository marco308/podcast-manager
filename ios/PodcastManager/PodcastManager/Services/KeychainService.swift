import Foundation
import Security

enum KeychainService {
    // Follows the app's bundle ID so forks with their own identifier get their
    // own keychain namespace; the fallback never applies to a real app bundle.
    private static let service = Bundle.main.bundleIdentifier ?? "PodcastManager"

    enum Key: String {
        case sessionId = "session_id"
        case csrfToken = "csrf_token"
    }

    /// Store a value, replacing any existing one.
    ///
    /// - Returns: `true` on success. The status used to be discarded, so a
    ///   failed write left the app looking signed in while holding no
    ///   credentials — every request then failed and the next launch silently
    ///   signed the user out (issue #163). On `false` the old value is still
    ///   there: deleting it before adding the new one lost both when the add
    ///   failed (issue #440).
    @discardableResult
    static func save(_ value: String, for key: Key) -> Bool {
        let data = Data(value.utf8)
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key.rawValue,
        ]

        let attributes: [String: Any] = [
            kSecValueData as String: data,
            // Only accessible while the device is unlocked, and never sync to iCloud
            // Keychain / follow a device restore. Tokens stay pinned to this install.
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
        ]

        var status = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
        if status == errSecItemNotFound {
            status = SecItemAdd(query.merging(attributes) { _, new in new } as CFDictionary, nil)
        }
        if status != errSecSuccess {
            print("Keychain write failed for \(key.rawValue): OSStatus \(status)")
            return false
        }
        return true
    }

    static func get(_ key: Key) -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key.rawValue,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]

        var result: AnyObject?
        let status = SecItemCopyMatching(query as CFDictionary, &result)

        guard status == errSecSuccess, let data = result as? Data else {
            return nil
        }

        return String(data: data, encoding: .utf8)
    }

    static func delete(_ key: Key) {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key.rawValue,
        ]
        SecItemDelete(query as CFDictionary)
    }

    static func clearAll() {
        delete(.sessionId)
        delete(.csrfToken)
    }
}
