import SwiftUI

struct AddPodcastsSheet: View {
    let playlistId: Int
    let existingPodcastIds: Set<Int>
    let onAdded: () async -> Void

    @Environment(\.dismiss) private var dismiss

    @State private var availablePodcasts: [Podcast] = []
    @State private var selectedIds: Set<Int> = []
    @State private var isLoading = true
    @State private var isAdding = false
    /// The list couldn't be loaded; replaces it, with a Retry.
    @State private var error: String?
    /// The add was refused; shown over the list, which keeps its selection
    /// so the user can try again (issue #440).
    @State private var addError: String?
    @State private var searchText = ""

    private var filteredPodcasts: [Podcast] {
        if searchText.isEmpty { return availablePodcasts }
        return availablePodcasts.filter {
            $0.name.localizedCaseInsensitiveContains(searchText) ||
            ($0.publisher?.localizedCaseInsensitiveContains(searchText) ?? false)
        }
    }

    var body: some View {
        NavigationStack {
            Group {
                if isLoading {
                    ProgressView("Loading podcasts...")
                } else if let error {
                    errorView(error)
                } else if availablePodcasts.isEmpty {
                    ContentUnavailableView(
                        "No Podcasts Available",
                        systemImage: "mic.slash",
                        description: Text("All podcasts are already in this playlist")
                    )
                } else {
                    podcastList
                }
            }
            .navigationTitle("Add Podcasts")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") {
                        dismiss()
                    }
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Add") {
                        Task { await addSelected() }
                    }
                    .disabled(selectedIds.isEmpty || isAdding)
                }
            }
            .task {
                await loadAvailablePodcasts()
            }
            .alert("Couldn't Add Podcasts", isPresented: .init(
                get: { addError != nil },
                set: { if !$0 { addError = nil } }
            )) {
                Button("OK") { addError = nil }
            } message: {
                if let addError {
                    Text(addError)
                }
            }
        }
    }

    private var podcastList: some View {
        List(filteredPodcasts) { podcast in
            Button {
                toggleSelection(podcast.id)
            } label: {
                HStack {
                    PodcastRow(podcast: podcast)

                    Spacer()

                    Image(systemName: selectedIds.contains(podcast.id) ? "checkmark.circle.fill" : "circle")
                        .font(.title3)
                        .foregroundStyle(selectedIds.contains(podcast.id) ? Color.accentColor : .secondary)
                }
            }
            .buttonStyle(.plain)
        }
        .listStyle(.plain)
        .searchable(text: $searchText, prompt: "Search podcasts")
    }

    private func errorView(_ message: String) -> some View {
        ContentUnavailableView {
            Label("Error", systemImage: "exclamationmark.triangle")
        } description: {
            Text(message)
        } actions: {
            Button("Retry") {
                Task { await loadAvailablePodcasts() }
            }
        }
    }

    private func toggleSelection(_ id: Int) {
        if selectedIds.contains(id) {
            selectedIds.remove(id)
        } else {
            selectedIds.insert(id)
        }
    }

    private func loadAvailablePodcasts() async {
        do {
            let allPodcasts = try await APIClient.shared.fetchAllPodcasts()
            availablePodcasts = allPodcasts.filter { !existingPodcastIds.contains($0.id) }
            error = nil
        } catch {
            self.error = error.localizedDescription
        }
        isLoading = false
    }

    private func addSelected() async {
        isAdding = true
        do {
            // Send ids in the displayed (name-sorted) list order, not Set
            // hash order, so playlist positions match what the user saw.
            let orderedIds = availablePodcasts.map(\.id).filter(selectedIds.contains)
            _ = try await APIClient.shared.addPodcastsToPlaylist(
                playlistId: playlistId,
                podcastIds: orderedIds
            )
            await onAdded()
            dismiss()
        } catch {
            addError = error.localizedDescription
        }
        isAdding = false
    }
}
