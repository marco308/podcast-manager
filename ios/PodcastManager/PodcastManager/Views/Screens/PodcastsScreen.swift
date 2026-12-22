import SwiftUI

struct PodcastsScreen: View {
    @State private var podcasts: [Podcast] = []
    @State private var isLoading = true
    /// Once true, a failed reload keeps what is on screen and says so in the
    /// toast instead of replacing it with the error view (issue #440).
    @State private var hasLoaded = false
    @State private var isSyncing = false
    @State private var error: String?
    @State private var statusMessage: String?
    @State private var searchText = ""

    private var filteredPodcasts: [Podcast] {
        if searchText.isEmpty { return podcasts }
        return podcasts.filter {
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
                } else if podcasts.isEmpty {
                    emptyView
                } else {
                    podcastList
                }
            }
            .navigationTitle("Podcasts")
            .toolbar {
                ToolbarItem(placement: .primaryAction) {
                    Button {
                        Task { await syncPodcasts() }
                    } label: {
                        if isSyncing {
                            ProgressView()
                        } else {
                            Image(systemName: "arrow.triangle.2.circlepath")
                        }
                    }
                    .disabled(isSyncing)
                    .accessibilityLabel(isSyncing ? "Syncing podcasts" : "Sync podcasts")
                }
            }
            .task {
                await loadPodcasts()
            }
            .refreshable {
                await loadPodcasts()
            }
            .statusToast($statusMessage)
        }
    }

    private var podcastList: some View {
        List(filteredPodcasts) { podcast in
            NavigationLink(value: podcast) {
                PodcastRow(podcast: podcast)
            }
        }
        .listStyle(.plain)
        .searchable(text: $searchText, prompt: "Search podcasts")
        .navigationDestination(for: Podcast.self) { podcast in
            PodcastDetailScreen(podcast: podcast) { updated in
                // Reflect detail-screen edits (e.g. the Sequential toggle)
                // in the list behind (issue #184).
                if let index = podcasts.firstIndex(where: { $0.id == updated.id }) {
                    podcasts[index] = updated
                }
            }
        }
    }

    private var emptyView: some View {
        ContentUnavailableView(
            "No Podcasts",
            systemImage: "mic.slash",
            description: Text("Tap sync to import your Spotify podcasts")
        )
    }

    private func errorView(_ message: String) -> some View {
        ContentUnavailableView {
            Label("Error", systemImage: "exclamationmark.triangle")
        } description: {
            Text(message)
        } actions: {
            Button("Retry") {
                Task { await loadPodcasts() }
            }
        }
    }

    private func loadPodcasts() async {
        do {
            podcasts = try await APIClient.shared.fetchAllPodcasts()
            error = nil
            hasLoaded = true
        } catch {
            guard !error.isCancellation else { return }
            if hasLoaded {
                withAnimation { statusMessage = "Couldn't refresh podcasts: \(error.localizedDescription)" }
            } else {
                self.error = error.localizedDescription
            }
        }
        isLoading = false
    }

    private func syncPodcasts() async {
        isSyncing = true
        await NotificationService.shared.requestAuthorization()
        do {
            let response = try await APIClient.shared.syncPodcasts()
            withAnimation {
                statusMessage = response.summary
            }
            NotificationService.shared.sendIfBackgrounded(
                title: "Podcast Sync Complete",
                body: response.summary,
                identifier: "podcast-sync"
            )
            await loadPodcasts()
        } catch {
            withAnimation {
                statusMessage = "Sync failed: \(error.localizedDescription)"
            }
        }
        isSyncing = false
    }
}
