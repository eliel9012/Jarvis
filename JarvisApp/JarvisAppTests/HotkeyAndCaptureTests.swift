import AppKit
import XCTest
@testable import Jarvis

@MainActor
final class HotkeyManagerTests: XCTestCase {
    private func makeManager(enabled: Bool = true) -> (HotkeyManager, () -> (Int, Int)) {
        let manager = HotkeyManager()
        var presses = 0
        var releases = 0
        manager.isEnabled = { enabled }
        manager.onPushToTalk = { presses += 1 }
        manager.onPushToTalkRelease = { releases += 1 }
        return (manager, { (presses, releases) })
    }

    func testOptionSpacePressAndReleaseAreConsumed() {
        let (manager, counts) = makeManager()
        XCTAssertTrue(manager.handle(type: .keyDown, keyCode: 49, option: true))
        XCTAssertTrue(manager.handle(type: .keyUp, keyCode: 49, option: true))
        XCTAssertEqual(counts().0, 1)
        XCTAssertEqual(counts().1, 1)
    }

    func testAutoRepeatDoesNotRestartListening() {
        let (manager, counts) = makeManager()
        manager.handle(type: .keyDown, keyCode: 49, option: true)
        XCTAssertTrue(manager.handle(type: .keyDown, keyCode: 49, option: true))
        XCTAssertEqual(counts().0, 1)
    }

    func testReleasingOptionFirstStillStopsListening() {
        let (manager, counts) = makeManager()
        manager.handle(type: .keyDown, keyCode: 49, option: true)
        XCTAssertTrue(manager.handle(type: .keyUp, keyCode: 49, option: false))
        XCTAssertEqual(counts().1, 1)
        XCTAssertFalse(manager.isHeld)
    }

    func testPlainSpaceAndDisabledShortcutPassThrough() {
        let (manager, counts) = makeManager()
        XCTAssertFalse(manager.handle(type: .keyDown, keyCode: 49, option: false))
        XCTAssertFalse(manager.handle(type: .keyUp, keyCode: 49, option: false))

        let (disabled, disabledCounts) = makeManager(enabled: false)
        XCTAssertFalse(disabled.handle(type: .keyDown, keyCode: 49, option: true))
        XCTAssertEqual(counts().0 + disabledCounts().0, 0)
    }
}

final class CaptureRetentionTests: XCTestCase {
    private var tmp: URL!

    override func setUpWithError() throws {
        tmp = FileManager.default.temporaryDirectory
            .appendingPathComponent("jarvis-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tmp, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: tmp)
    }

    private func makeCapture() throws -> URL {
        let url = tmp.appendingPathComponent("capture.wav")
        try Data("RIFF".utf8).write(to: url)
        return url
    }

    func testCaptureIsDeletedByDefault() throws {
        let capture = try makeCapture()
        let kept = TemporaryAudioFiles.finishCapture(
            capture, keep: false, directory: tmp.appendingPathComponent("rec")
        )
        XCTAssertNil(kept)
        XCTAssertFalse(FileManager.default.fileExists(atPath: capture.path))
    }

    func testCaptureIsMovedWhenKeepAudioIsOn() throws {
        let capture = try makeCapture()
        let directory = tmp.appendingPathComponent("rec")
        let kept = try XCTUnwrap(
            TemporaryAudioFiles.finishCapture(capture, keep: true, directory: directory)
        )
        XCTAssertFalse(FileManager.default.fileExists(atPath: capture.path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: kept.path))
        XCTAssertEqual(kept.deletingLastPathComponent().standardizedFileURL, directory.standardizedFileURL)
        XCTAssertTrue(kept.lastPathComponent.hasPrefix("jarvis_"))
    }
}
