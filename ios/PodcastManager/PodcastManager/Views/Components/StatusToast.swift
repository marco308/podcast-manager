import SwiftUI

extension View {
    /// Show `message` briefly at the bottom of the screen, then clear it.
    func statusToast(_ message: Binding<String?>) -> some View {
        modifier(StatusToast(message: message))
    }
}

private struct StatusToast: ViewModifier {
    @Binding var message: String?

    func body(content: Content) -> some View {
        content.overlay(alignment: .bottom) {
            if let message {
                Text(message)
                    .font(.footnote.bold())
                    .multilineTextAlignment(.center)
                    .padding(.horizontal, 16)
                    .padding(.vertical, 8)
                    .background(.ultraThinMaterial)
                    // Not a Capsule: that cuts into the text once it wraps.
                    .clipShape(RoundedRectangle(cornerRadius: 16))
                    .padding(.horizontal, 16)
                    .padding(.bottom, 8)
                    .transition(.move(edge: .bottom).combined(with: .opacity))
                    .task(id: message) {
                        // Keyed on the message so a replacement toast
                        // restarts the timer instead of inheriting the
                        // dying one (issue #181). Longer messages, such as
                        // the skipped-reconcile warning, get time to be read.
                        try? await Task.sleep(for: .seconds(max(3, message.count / 15)))
                        if !Task.isCancelled {
                            withAnimation { self.message = nil }
                        }
                    }
            }
        }
    }
}
