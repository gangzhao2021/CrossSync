import XCTest
@testable import CrossSync

final class AutoBackupTests: XCTestCase {
    private let start = Date(timeIntervalSince1970: 1_700_000_000)

    func testOnlyPhotosTakenSinceBackupWasTurnedOnAreSent() {
        let candidates: [AutoBackupPlanner.Candidate] = [
            .init(identifier: "old", created: start.addingTimeInterval(-60)),
            .init(identifier: "new", created: start.addingTimeInterval(60)),
            .init(identifier: "undated", created: nil),
        ]
        XCTAssertEqual(AutoBackupPlanner.pending(candidates, backedUp: [], since: start), ["new"])
    }

    func testIncludingExistingPhotosSendsEverythingOldestFirst() {
        let candidates: [AutoBackupPlanner.Candidate] = [
            .init(identifier: "b", created: start.addingTimeInterval(20)),
            .init(identifier: "a", created: start.addingTimeInterval(10)),
            .init(identifier: "undated", created: nil),
        ]
        XCTAssertEqual(AutoBackupPlanner.pending(candidates, backedUp: [], since: nil), ["undated", "a", "b"])
    }

    func testAlreadyBackedUpAndRepeatedAssetsAreSkipped() {
        // The same photo can appear in two selected albums.
        let candidates: [AutoBackupPlanner.Candidate] = [
            .init(identifier: "a", created: start),
            .init(identifier: "a", created: start),
            .init(identifier: "done", created: start),
        ]
        XCTAssertEqual(AutoBackupPlanner.pending(candidates, backedUp: ["done"], since: nil), ["a"])
    }

    func testLedgerIsIncrementalAndScopedToServerAcrossLaunches() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: directory) }
        let a = String(repeating: "a", count: 32)
        let b = String(repeating: "b", count: 32)
        let ledger = BackupLedger(directory: directory)
        try await ledger.markBackedUp("photo-1", on: a)
        let file = directory.appendingPathComponent("backup-" + a + ".jsonl")
        let original = try Data(contentsOf: file)
        try await ledger.markBackedUp("photo-1", on: a)
        XCTAssertEqual(try Data(contentsOf: file), original)
        try await ledger.markBackedUp("photo-2", on: a)
        XCTAssertTrue(try Data(contentsOf: file).starts(with: original))
        let restarted = BackupLedger(directory: directory)
        let saved = try await restarted.snapshot(for: a)
        let other = try await restarted.snapshot(for: b)
        XCTAssertEqual(saved, ["photo-1", "photo-2"])
        XCTAssertTrue(other.isEmpty)
    }
}
