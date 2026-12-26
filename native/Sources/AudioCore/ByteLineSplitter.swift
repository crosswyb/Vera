import Darwin
import Foundation

/// Cursor-indexed newline splitter eliminating O(N^2) `Data.removeSubrange(...end)` memmoves
/// when draining multi-line pipe chunks from helper processes.
public struct ByteLineSplitter: Sendable {
    private var buffer: [UInt8] = []
    private var cursor: Int = 0
    public let maxLineBytes: Int?

    public init(maxLineBytes: Int? = nil, initialCapacity: Int = 8_192) {
        self.maxLineBytes = maxLineBytes
        self.buffer.reserveCapacity(initialCapacity)
    }

    public var bufferedBytes: Int {
        buffer.count - cursor
    }

    @discardableResult
    public mutating func append(_ data: Data, onLine: (Data) -> Void) -> Bool {
        data.withUnsafeBytes { raw in
            append(raw.bindMemory(to: UInt8.self), onLine: onLine)
        }
    }

    @discardableResult
    public mutating func append(_ bytes: ArraySlice<UInt8>, onLine: (Data) -> Void) -> Bool {
        bytes.withUnsafeBufferPointer { buf in
            append(buf, onLine: onLine)
        }
    }

    @discardableResult
    public mutating func append(_ bytes: UnsafeBufferPointer<UInt8>, onLine: (Data) -> Void) -> Bool {
        if !bytes.isEmpty {
            compactIfNeeded(incomingCount: bytes.count)
            buffer.append(contentsOf: bytes)
        }
        while cursor < buffer.count {
            guard let end = findNewline(from: cursor) else { break }
            let lineLen = end - cursor
            if let limit = maxLineBytes, lineLen > limit {
                return false
            }
            let line = Data(buffer[cursor..<end])
            cursor = end + 1
            onLine(line)
        }
        if cursor == buffer.count {
            buffer.removeAll(keepingCapacity: true)
            cursor = 0
        } else if cursor >= 4_096 && cursor * 2 >= buffer.count {
            compactNow()
        }
        if let limit = maxLineBytes, (buffer.count - cursor) > limit {
            return false
        }
        return true
    }

    public mutating func reset() {
        buffer.removeAll(keepingCapacity: true)
        cursor = 0
    }

    private func findNewline(from start: Int) -> Int? {
        let remaining = buffer.count - start
        guard remaining > 0 else { return nil }
        return buffer.withUnsafeBytes { raw -> Int? in
            guard let base = raw.baseAddress else { return nil }
            guard let found = memchr(base.advanced(by: start), 10, remaining) else { return nil }
            return base.distance(to: found)
        }
    }

    private mutating func compactIfNeeded(incomingCount: Int) {
        if cursor == buffer.count {
            buffer.removeAll(keepingCapacity: true)
            cursor = 0
        } else if cursor > 0 && (buffer.count + incomingCount > buffer.capacity) && cursor >= 4_096 {
            compactNow()
        }
    }

    private mutating func compactNow() {
        let remaining = buffer.count - cursor
        if remaining > 0 {
            buffer.withUnsafeMutableBytes { raw in
                guard let base = raw.baseAddress else { return }
                memmove(base, base.advanced(by: cursor), remaining)
            }
            buffer.removeLast(cursor)
        } else {
            buffer.removeAll(keepingCapacity: true)
        }
        cursor = 0
    }
}
