import SwiftUI

struct SettingsScreen: View {
    @Environment(AuthService.self) private var authService
    @State private var jobs: [Job] = []
    @State private var jobsLoading = false
    @State private var jobsError: String?
    @State private var scheduleDates = [Calendar.current.date(from: DateComponents(hour: 4, minute: 0))!]
    @State private var isSavingSchedule = false
    @State private var showScheduleSaved = false
    @State private var scheduleError: String?
    @State private var showDeleteConfirmation = false
    @State private var isDeletingAccount = false
    @State private var deleteError: String?

    var body: some View {
        NavigationStack {
            List {
                if authService.isDemo {
                    Section {
                        Label("Demo mode", systemImage: "sparkles")
                            .font(.headline)
                    } footer: {
                        Text(
                            "You're exploring sample data. Nothing here touches Spotify, and changes "
                                + "reset when the app restarts. Exit the demo to connect your own server."
                        )
                    }
                }

                if let user = authService.currentUser {
                    Section("Account") {
                        HStack {
                            Image(systemName: "person.circle.fill")
                                .font(.title)
                                .foregroundStyle(Color.accentColor)
                            VStack(alignment: .leading) {
                                Text(user.displayName ?? "Spotify User")
                                    .font(.headline)
                                if let email = user.email {
                                    Text(email)
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }
                            }
                        }
                    }
                }

                Section {
                    if jobsLoading && jobs.isEmpty {
                        HStack {
                            Spacer()
                            ProgressView()
                            Spacer()
                        }
                    } else if jobs.isEmpty, let jobsError {
                        VStack(alignment: .leading, spacing: 8) {
                            Label(jobsError, systemImage: "exclamationmark.triangle")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                            Button("Retry") {
                                Task { await loadJobs() }
                            }
                            .font(.caption.weight(.semibold))
                        }
                        .padding(.vertical, 4)
                    } else {
                        // A failed reload keeps the jobs already listed (issue #440).
                        if let jobsError {
                            Label(jobsError, systemImage: "exclamationmark.triangle")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        ForEach(jobs) { job in
                            VStack(alignment: .leading, spacing: 6) {
                                HStack {
                                    Text(job.name)
                                        .font(.subheadline.weight(.medium))
                                    Spacer()
                                    Text(job.type == "cron" ? "Scheduled" : "Interval")
                                        .font(.caption2)
                                        .padding(.horizontal, 6)
                                        .padding(.vertical, 2)
                                        .background(job.type == "cron" ? Color.blue.opacity(0.15) : Color.green.opacity(0.15))
                                        .foregroundStyle(job.type == "cron" ? .blue : .green)
                                        .clipShape(Capsule())
                                }

                                if let nextRun = job.nextRun {
                                    HStack(spacing: 4) {
                                        Image(systemName: "clock")
                                            .font(.caption2)
                                            .foregroundStyle(.secondary)
                                        Text("Next: \(relativeTime(nextRun))")
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                    }
                                }

                                if let lastRun = job.lastRun {
                                    HStack(spacing: 4) {
                                        Image(systemName: job.lastRunSymbol)
                                            .font(.caption2)
                                            .foregroundStyle(job.lastRunFailed ? AnyShapeStyle(.red) : AnyShapeStyle(.secondary))
                                            .accessibilityLabel(job.lastRunAccessibilityLabel)
                                        Text(job.lastRunFailed ? "Last: \(relativeTime(lastRun)), failed" : "Last: \(relativeTime(lastRun))")
                                            .font(.caption)
                                            .foregroundStyle(job.lastRunFailed ? AnyShapeStyle(.red) : AnyShapeStyle(.secondary))
                                    }
                                }

                                if job.type == "cron", let times = job.runTimesLabel {
                                    HStack(spacing: 4) {
                                        Image(systemName: "calendar")
                                            .font(.caption2)
                                            .foregroundStyle(.secondary)
                                        Text(job.scheduleTimezone.map { "Daily at \(times) (\($0))" } ?? "Daily at \(times)")
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                    }
                                }

                                if job.type == "interval", let interval = job.intervalMinutes {
                                    HStack(spacing: 4) {
                                        Image(systemName: "repeat")
                                            .font(.caption2)
                                            .foregroundStyle(.secondary)
                                        Text("Every \(formatInterval(interval))")
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                    }
                                }

                                if job.isConfigurable {
                                    Divider()
                                    Text(job.scheduleTimezone.map { "Times are the server's, in \($0)." }
                                         ?? "Times are the server's, in its time zone.")
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                    ForEach(scheduleDates.indices, id: \.self) { index in
                                        HStack {
                                            DatePicker(
                                                "Update time",
                                                selection: $scheduleDates[index],
                                                displayedComponents: .hourAndMinute
                                            )
                                            .labelsHidden()

                                            if scheduleDates.count > 1 {
                                                Button {
                                                    scheduleDates.remove(at: index)
                                                } label: {
                                                    Image(systemName: "minus.circle.fill")
                                                        .foregroundStyle(.red)
                                                }
                                                .buttonStyle(.borderless)
                                                .accessibilityLabel("Remove this run time")
                                            }
                                        }
                                    }
                                    HStack {
                                        if scheduleDates.count < (job.maxScheduleTimes ?? 1) {
                                            Button {
                                                // Eight hours after the last run: a sensible
                                                // spread for up to three a day.
                                                let last = scheduleDates.last ?? Date()
                                                scheduleDates.append(last.addingTimeInterval(8 * 3600))
                                            } label: {
                                                Label("Add time", systemImage: "plus.circle")
                                                    .font(.caption)
                                            }
                                            .buttonStyle(.borderless)
                                        }

                                        Spacer()

                                        if isSavingSchedule {
                                            ProgressView()
                                                .controlSize(.small)
                                        } else if showScheduleSaved {
                                            Image(systemName: "checkmark.circle.fill")
                                                .foregroundStyle(.green)
                                        } else if scheduleError != nil {
                                            Image(systemName: "exclamationmark.circle.fill")
                                                .foregroundStyle(.red)
                                        }

                                        Button("Save") {
                                            Task { await saveSchedule() }
                                        }
                                        .buttonStyle(.borderedProminent)
                                        .controlSize(.small)
                                        .disabled(isSavingSchedule)
                                    }

                                    if let scheduleError {
                                        Text(scheduleError)
                                            .font(.caption)
                                            .foregroundStyle(.red)
                                    }
                                }
                            }
                            .padding(.vertical, 4)
                        }
                    }
                } header: {
                    Text("Scheduled Jobs")
                }

                Section("About") {
                    HStack {
                        Text("Server")
                        Spacer()
                        Text(serverLabel)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)
                            .truncationMode(.middle)
                    }
                    HStack {
                        Text("Version")
                        Spacer()
                        Text(AppVersion.label)
                            .foregroundStyle(.secondary)
                    }
                }

                Section {
                    Button(authService.isDemo ? "Exit Demo" : "Sign Out", role: .destructive) {
                        Task { await authService.logout() }
                    }
                }

                // Required in-app by App Store Guideline 5.1.1(v) (issue #266).
                Section {
                    Button(role: .destructive) {
                        showDeleteConfirmation = true
                    } label: {
                        HStack {
                            Text("Delete Account")
                            if isDeletingAccount {
                                Spacer()
                                ProgressView()
                            }
                        }
                    }
                    .disabled(isDeletingAccount)
                    // Anchored on the button: attached to the List, iOS 26
                    // never presented it.
                    .confirmationDialog(
                        "Delete your account?",
                        isPresented: $showDeleteConfirmation,
                        titleVisibility: .visible
                    ) {
                        Button("Delete Account", role: .destructive) {
                            Task { await deleteAccount() }
                        }
                    } message: {
                        Text(
                            "This can't be undone. To also remove this app's access to Spotify, "
                                + "go to the Apps page of your Spotify account."
                        )
                    }
                } footer: {
                    Text(
                        "Deletes your account and playlists from your server, and your podcast "
                            + "library unless another account on the server still uses it. "
                            + "Playlists already on Spotify stay there."
                    )
                }
            }
            .navigationTitle("Settings")
            .alert("Couldn't delete your account", isPresented: .init(
                get: { deleteError != nil },
                set: { if !$0 { deleteError = nil } }
            )) {
                Button("OK") { deleteError = nil }
            } message: {
                if let deleteError {
                    Text(deleteError)
                }
            }
            .task {
                await loadJobs()
            }
        }
    }

    private var serverLabel: String {
        if authService.isDemo { return "Demo (sample data)" }
        return ServerConfig.baseURL?.absoluteString ?? "Not configured"
    }

    private func deleteAccount() async {
        isDeletingAccount = true
        defer { isDeletingAccount = false }
        do {
            try await authService.deleteAccount()
        } catch {
            deleteError = error.localizedDescription
        }
    }

    private func loadJobs() async {
        jobsLoading = true
        defer { jobsLoading = false }
        do {
            let response = try await APIClient.shared.fetchJobsStatus()
            jobs = response.jobs
            jobsError = nil
            // Set initial schedule from configurable job
            if let configurable = response.jobs.first(where: { $0.isConfigurable }) {
                let dates = configurable.runTimes.compactMap {
                    Calendar.current.date(from: DateComponents(hour: $0.hour, minute: $0.minute))
                }
                if !dates.isEmpty { scheduleDates = dates }
            }
        } catch {
            guard !error.isCancellation else { return }
            jobsError = "Couldn't load jobs: \(error.localizedDescription)"
        }
    }

    private func saveSchedule() async {
        let times = scheduleDates.compactMap { date -> JobSchedule? in
            let components = Calendar.current.dateComponents([.hour, .minute], from: date)
            guard let hour = components.hour, let minute = components.minute else { return nil }
            return JobSchedule(hour: hour, minute: minute)
        }
        guard !times.isEmpty else { return }

        isSavingSchedule = true
        defer { isSavingSchedule = false }
        scheduleError = nil

        do {
            _ = try await APIClient.shared.updateJobSchedule(times: times)
            showScheduleSaved = true
            await loadJobs()
            try? await Task.sleep(for: .seconds(2))
            showScheduleSaved = false
        } catch {
            scheduleError = "Couldn't save schedule: \(error.localizedDescription)"
        }
    }

    private func relativeTime(_ isoString: String) -> String {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]

        // Try with fractional seconds first, then without
        guard let date = formatter.date(from: isoString) ?? {
            formatter.formatOptions = [.withInternetDateTime]
            return formatter.date(from: isoString)
        }() else {
            return isoString
        }

        let relFormatter = RelativeDateTimeFormatter()
        relFormatter.unitsStyle = .abbreviated
        return relFormatter.localizedString(for: date, relativeTo: Date())
    }

    private func formatInterval(_ minutes: Int) -> String {
        if minutes >= 60 {
            let hours = minutes / 60
            let mins = minutes % 60
            if mins == 0 {
                return hours == 1 ? "hour" : "\(hours) hours"
            }
            return "\(hours)h \(mins)m"
        }
        return "\(minutes) min"
    }
}
