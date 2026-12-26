import Accelerate
import Foundation

/// Exact group-medoid query reduction matching `SpeakerMatcher.matchLocalEmbedding`.
///
/// Given a speaker group's utterance embeddings (256-dim Community-1 WeSpeaker vectors),
/// produces the single L2-normalized inlier-averaged query vector (or `nil` if the group
/// fails the >= 75% medoid-inlier consistency gate, preserving bimodal abstention).
///
/// Running this inside `SpeakerWorker` lets `analyze_file` transmit one 256-float vector
/// per speaker group (`group_queries`) instead of thousands of per-segment embeddings over IPC.
public enum SpeakerGroupMedoid {
    public static let defaultDimension = 256
    public static let inlierCosineThreshold: Double = 0.45

    private static func normalizeVectorDouble(_ vector: [Float], dimension: Int) -> [Double]? {
        guard vector.count == dimension, vector.allSatisfy({ $0.isFinite }) else { return nil }
        let values = vector.map(Double.init)
        var sumSq = 0.0
        vDSP_svesqD(values, 1, &sumSq, vDSP_Length(dimension))
        let norm = sqrt(sumSq)
        guard norm.isFinite && norm > 1e-8 else { return nil }
        var invNorm = 1.0 / norm
        var out = [Double](repeating: 0.0, count: dimension)
        vDSP_vsmulD(values, 1, &invNorm, &out, 1, vDSP_Length(dimension))
        return out
    }

    @discardableResult
    private static func normalizeVectorFloat32(
        _ vector: [Float],
        dimension: Int,
        into dst: UnsafeMutablePointer<Float>
    ) -> Bool {
        guard vector.count == dimension else { return false }
        var sumSq: Float = 0
        vector.withUnsafeBufferPointer { src in
            guard let base = src.baseAddress else { return }
            vDSP_svesq(base, 1, &sumSq, vDSP_Length(dimension))
            if sumSq.isFinite && sumSq > 1e-16 {
                var invNorm = Float(1.0 / sqrt(Double(sumSq)))
                vDSP_vsmul(base, 1, &invNorm, dst, 1, vDSP_Length(dimension))
            }
        }
        if sumSq.isFinite && sumSq > 1e-16 {
            return true
        }
        guard let fallback = normalizeVectorDouble(vector, dimension: dimension) else { return false }
        for i in 0..<dimension {
            dst[i] = Float(fallback[i])
        }
        return true
    }

    @inline(__always)
    private static func dotFloat32(
        _ a: UnsafePointer<Float>,
        _ b: UnsafePointer<Float>,
        dimension: Int
    ) -> Double {
        var result: Float = 0
        vDSP_dotpr(a, 1, b, 1, &result, vDSP_Length(dimension))
        return Double(result)
    }

    /// Computes the exact medoid-trimmed, L2-normalized query vector for a group of embeddings.
    /// Returns `nil` when no valid vectors exist or when `< 75%` of valid vectors agree with
    /// the medoid (`cos >= 0.45`) for groups with `>= 4` valid embeddings.
    public static func computeNormalizedQuery(
        from queries: [[Float]],
        dimension: Int = defaultDimension
    ) -> [Float]? {
        guard !queries.isEmpty, dimension > 0 else { return nil }
        var queryMat = [Float](repeating: 0, count: queries.count * dimension)
        var validCount = 0
        queryMat.withUnsafeMutableBufferPointer { dst in
            guard let base = dst.baseAddress else { return }
            for raw in queries {
                if normalizeVectorFloat32(raw, dimension: dimension, into: base.advanced(by: validCount * dimension)) {
                    validCount += 1
                }
            }
        }
        guard validCount > 0 else { return nil }

        let activeIndices: [Int]
        if validCount >= 4 {
            // Match the host's vDSP reduction order. A different GEMM can
            // change a near-tie and flip the 75% abstention decision.
            var transposed = [Float](repeating: 0, count: validCount * dimension)
            vDSP_mtrans(queryMat, 1, &transposed, 1, vDSP_Length(dimension), vDSP_Length(validCount))
            let tileRows = min(validCount, 1024)
            var gramBuf = [Float](repeating: 0, count: tileRows * validCount)
            var bestMedoidIdx = 0
            var bestSupport = -1.0
            var rowStart = 0
            while rowStart < validCount {
                let count = min(tileRows, validCount - rowStart)
                queryMat.withUnsafeBufferPointer { mat in
                    gramBuf.withUnsafeMutableBufferPointer { out in
                        guard let a = mat.baseAddress, let c = out.baseAddress else { return }
                        vDSP_mmul(
                            a.advanced(by: rowStart * dimension), 1,
                            transposed, 1, c, 1,
                            vDSP_Length(count), vDSP_Length(validCount), vDSP_Length(dimension)
                        )
                    }
                }
                gramBuf.withUnsafeBufferPointer { buf in
                    guard let ptr = buf.baseAddress else { return }
                    for localRow in 0..<count {
                        // Accumulate positives in the host's original order, including
                        // near ties. Avoid a range iterator per element of the Gram matrix.
                        let row = ptr.advanced(by: localRow * validCount)
                        var support = 0.0
                        var j = 0
                        while j < validCount {
                            let dot = Double(row[j])
                            if dot > 0 { support += dot }
                            j += 1
                        }
                        if support > bestSupport {
                            bestSupport = support
                            bestMedoidIdx = rowStart + localRow
                        }
                    }
                }
                rowStart += count
            }
            var inliers: [Int] = []
            inliers.reserveCapacity(validCount)
            queryMat.withUnsafeBufferPointer { mat in
                guard let base = mat.baseAddress else { return }
                let medoidPtr = base.advanced(by: bestMedoidIdx * dimension)
                for j in 0..<validCount {
                    if dotFloat32(medoidPtr, base.advanced(by: j * dimension), dimension: dimension) >= inlierCosineThreshold {
                        inliers.append(j)
                    }
                }
            }
            guard inliers.count * 4 >= validCount * 3 else { return nil }
            activeIndices = inliers
        } else {
            activeIndices = Array(0..<validCount)
        }

        var avg = [Double](repeating: 0.0, count: dimension)
        queryMat.withUnsafeBufferPointer { mat in
            guard let base = mat.baseAddress else { return }
            // Vectorize across dimensions only. Rows must still add in segment order.
            var values = [Double](repeating: 0, count: dimension)
            avg.withUnsafeMutableBufferPointer { sums in
                guard let totals = sums.baseAddress else { return }
                for idx in activeIndices {
                    let row = base.advanced(by: idx * dimension)
                    vDSP_vspdp(row, 1, &values, 1, vDSP_Length(dimension))
                    vDSP_vaddD(totals, 1, values, 1, totals, 1, vDSP_Length(dimension))
                }
            }
        }
        var avgSumSq = 0.0
        vDSP_svesqD(avg, 1, &avgSumSq, vDSP_Length(dimension))
        let avgNorm = sqrt(avgSumSq)
        guard avgNorm.isFinite && avgNorm > 1e-8 else { return nil }
        var query = [Float](repeating: 0, count: dimension)
        let invAvgNorm = 1.0 / avgNorm
        for d in 0..<dimension { query[d] = Float(avg[d] * invAvgNorm) }
        return query
    }

    /// Computes `[groupID: normalizedMedoidQuery]` in exact segment order, omitting groups
    /// that fail the medoid consistency gate.
    public static func computeGroupQueries(
        embeddingsByGroup: [String: [[Float]]],
        dimension: Int = defaultDimension
    ) -> [String: [Float]] {
        var result: [String: [Float]] = [:]
        result.reserveCapacity(embeddingsByGroup.count)
        for (gid, vecs) in embeddingsByGroup {
            if let q = computeNormalizedQuery(from: vecs, dimension: dimension) {
                result[gid] = q
            }
        }
        return result
    }
}
