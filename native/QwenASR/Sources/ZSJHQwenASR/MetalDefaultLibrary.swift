import Darwin
import Foundation
import MLX
import Metal
import ObjectiveC.runtime

/// Runtime Metal default-library provider for CommandLineTools builds without `xcrun metal`.
/// When a precompiled `mlx.metallib` exists beside the executable, MLX loads it directly.
/// Otherwise, each MLX default `.metal` translation unit is compiled via `Metal.framework`
/// with per-unit in-flight deduplication and optional background prewarming of core Qwen units.
final class RuntimeCompositeMetalLibrary: NSObject, @unchecked Sendable {
    /// Reserved key embedded inside flat `[String: String]` `mlx-default-shaders.json` bundles
    /// containing a JSON-encoded `[kernelName: unitName]` static lookup index.
    static let symbolIndexKey = "__symbol_index__"

    /// Core Metal shader units exercised during Qwen3-ASR audio encoding & text decoding,
    /// ordered heaviest-first so background parallel compilation hides behind weight loading.
    /// `steel/attn/kernels/steel_attention.metal` (JIT-compiled via `jit_kernels.cpp`),
    /// `conv.metal`, and `fence.metal` remain in the on-demand registry without eager prewarm.
    static let qwenCoreUnits: [String] = [
        "scaled_dot_product_attention.metal",
        "rms_norm.metal",
        "layer_norm.metal",
        "rope.metal",
        "arg_reduce.metal",
    ]

    private final class UnitCompileFlight: @unchecked Sendable {
        private let condition = NSCondition()
        private var finished = false
        private var result: Result<(any MTLLibrary, Set<String>), Error>?

        func wait() throws -> (any MTLLibrary, Set<String>) {
            condition.lock()
            while !finished {
                condition.wait()
            }
            let outcome = result!
            condition.unlock()
            return try outcome.get()
        }

        func complete(_ outcome: Result<(any MTLLibrary, Set<String>), Error>) {
            condition.lock()
            result = outcome
            finished = true
            condition.broadcast()
            condition.unlock()
        }
    }

    private let metalDevice: any MTLDevice
    private let sources: [String: String]
    private let sortedUnitKeys: [String]
    private let staticSymbolIndex: [String: String]
    private let lock = NSLock()
    private var sourceUTF8Cache: [String: [UInt8]]?
    private var compiled: [String: any MTLLibrary] = [:]
    private var inFlight: [String: UnitCompileFlight] = [:]
    private var compileAttempts: [String: Int] = [:]
    private var functionToUnit: [String: String] = [:]
    private var unitFunctions: [String: Set<String>] = [:]
    private var missingFunctions: Set<String> = []
    private var prewarmStarted = false
    private let prewarmGroup = DispatchGroup()
    @objc var label: String? = "com.zsjh.qwenasr.mlx-default"

    init(device: any MTLDevice, sources: [String: String], staticSymbolIndex: [String: String]? = nil) {
        self.metalDevice = device
        var cleanedSources = sources
        let rawEmbeddedIndex = cleanedSources.removeValue(forKey: Self.symbolIndexKey)
        var resolvedIndex: [String: String] = [:]
        if let rawEmbeddedIndex,
           let indexData = rawEmbeddedIndex.data(using: .utf8),
           let decoded = try? JSONDecoder().decode([String: String].self, from: indexData) {
            resolvedIndex.reserveCapacity(decoded.count)
            for (symbol, unit) in decoded where cleanedSources[unit] != nil {
                resolvedIndex[symbol] = unit
            }
        }
        if let explicit = staticSymbolIndex {
            for (symbol, unit) in explicit where cleanedSources[unit] != nil {
                resolvedIndex[symbol] = unit
            }
        }
        self.sources = cleanedSources
        self.sortedUnitKeys = cleanedSources.keys.sorted()
        self.staticSymbolIndex = resolvedIndex
        super.init()
    }

    internal var staticSymbolCountForTesting: Int { staticSymbolIndex.count }
    internal var registeredUnitCountForTesting: Int { sortedUnitKeys.count }

    @objc var device: any MTLDevice { metalDevice }

    @objc var functionNames: [String] {
        lock.lock()
        let names = Array(functionToUnit.keys)
        lock.unlock()
        return names
    }

    private func cachedLibrary(forFunction name: String) -> (hit: (any MTLLibrary)?, knownMissing: Bool) {
        lock.lock()
        defer { lock.unlock() }
        if let unit = functionToUnit[name], let lib = compiled[unit] {
            return (lib, false)
        }
        return (nil, missingFunctions.contains(name))
    }

    private func markMissing(_ name: String) {
        lock.lock()
        if functionToUnit[name] == nil {
            missingFunctions.insert(name)
        }
        lock.unlock()
    }

    @objc(newFunctionWithName:)
    func newFunction(withName name: String) -> (any MTLFunction)? {
        let cached = cachedLibrary(forFunction: name)
        if let lib = cached.hit {
            return lib.makeFunction(name: name)
        }
        if cached.knownMissing {
            return nil
        }
        var inspectedAllUnits = true
        for unit in candidateUnits(for: name) {
            guard let (lib, names) = try? libraryAndFunctions(forUnit: unit) else {
                inspectedAllUnits = false
                continue
            }
            if names.contains(name), let fn = lib.makeFunction(name: name) {
                return fn
            }
        }
        // A failed compilation leaves the unit's symbols unknown. Retry it on the next lookup.
        if inspectedAllUnits { markMissing(name) }
        return nil
    }

    @objc(newFunctionWithDescriptor:error:)
    func newFunction(withDescriptor descriptor: MTLFunctionDescriptor) throws -> any MTLFunction {
        let targetName = descriptor.name ?? ""
        let cached = cachedLibrary(forFunction: targetName)
        if let lib = cached.hit {
            return try lib.makeFunction(descriptor: descriptor)
        }
        if !cached.knownMissing {
            var lastError: Error?
            for unit in candidateUnits(for: targetName) {
                do {
                    let (lib, names) = try libraryAndFunctions(forUnit: unit)
                    if names.contains(targetName) {
                        return try lib.makeFunction(descriptor: descriptor)
                    }
                } catch {
                    lastError = error
                }
            }
            if lastError == nil {
                markMissing(targetName)
            }
            if let lastError {
                throw lastError
            }
        }
        throw NSError(
            domain: "ZSJHQwenASR.Metal",
            code: 404,
            userInfo: [NSLocalizedDescriptionKey: "Metal kernel not found: \(targetName)"]
        )
    }

    @objc(newFunctionWithName:constantValues:error:)
    func newFunction(withName name: String, constantValues: MTLFunctionConstantValues) throws -> any MTLFunction {
        let cached = cachedLibrary(forFunction: name)
        if let lib = cached.hit {
            return try lib.makeFunction(name: name, constantValues: constantValues)
        }
        if !cached.knownMissing {
            var lastError: Error?
            for unit in candidateUnits(for: name) {
                do {
                    let (lib, names) = try libraryAndFunctions(forUnit: unit)
                    if names.contains(name) {
                        return try lib.makeFunction(name: name, constantValues: constantValues)
                    }
                } catch {
                    lastError = error
                }
            }
            if lastError == nil {
                markMissing(name)
            }
            if let lastError {
                throw lastError
            }
        }
        throw NSError(
            domain: "ZSJHQwenASR.Metal",
            code: 404,
            userInfo: [NSLocalizedDescriptionKey: "Metal specialized kernel not found: \(name)"]
        )
    }

    /// Compile the core Qwen3-ASR Metal shader units concurrently in the background so their
    /// compilation overlaps with reading model weights from disk. Safe to call alongside on-demand
    /// kernel lookups: per-unit `UnitCompileFlight` deduplication guarantees each unit is compiled
    /// at most once.
    func prewarmCoreUnitsInBackground(units: [String]? = nil) {
        lock.lock()
        guard !prewarmStarted else {
            lock.unlock()
            return
        }
        prewarmStarted = true
        lock.unlock()

        let requested = units ?? Self.qwenCoreUnits
        let targets = requested.filter { sources[$0] != nil }
        guard !targets.isEmpty else { return }

        let maxConcurrent = min(4, max(2, ProcessInfo.processInfo.activeProcessorCount / 2))
        let semaphore = DispatchSemaphore(value: maxConcurrent)
        let queue = DispatchQueue(
            label: "com.zsjh.qwenasr.metal-prewarm",
            qos: .userInitiated,
            attributes: .concurrent
        )
        for unit in targets {
            prewarmGroup.enter()
            queue.async { [weak self] in
                semaphore.wait()
                defer {
                    semaphore.signal()
                    self?.prewarmGroup.leave()
                }
                guard let self else { return }
                _ = try? self.libraryAndFunctions(forUnit: unit)
            }
        }
    }

    func waitForPrewarm() {
        prewarmGroup.wait()
    }

    func compileAttemptsSnapshot() -> [String: Int] {
        lock.lock()
        let copy = compileAttempts
        lock.unlock()
        return copy
    }

    func compiledUnitNames() -> Set<String> {
        lock.lock()
        let names = Set(compiled.keys)
        lock.unlock()
        return names
    }

    private func libraryAndFunctions(forUnit unit: String) throws -> (any MTLLibrary, Set<String>) {
        let flight: UnitCompileFlight
        let source: String

        lock.lock()
        if let cached = compiled[unit], let names = unitFunctions[unit] {
            lock.unlock()
            return (cached, names)
        }
        if let existingFlight = inFlight[unit] {
            lock.unlock()
            return try existingFlight.wait()
        }
        guard let unitSource = sources[unit] else {
            lock.unlock()
            throw NSError(
                domain: "ZSJHQwenASR.Metal",
                code: 2,
                userInfo: [NSLocalizedDescriptionKey: "Missing shader unit: \(unit)"]
            )
        }
        let newFlight = UnitCompileFlight()
        inFlight[unit] = newFlight
        compileAttempts[unit, default: 0] += 1
        flight = newFlight
        source = unitSource
        lock.unlock()

        let options = MTLCompileOptions()
        // Match upstream CMakeLists.txt `-fno-fast-math` for default.metallib numerical stability.
        options.mathMode = .safe
        if #available(macOS 26.0, *) {
            options.languageVersion = .version4_0
        } else {
            options.languageVersion = .version3_2
        }

        do {
            let built = try metalDevice.makeLibrary(source: source, options: options)
            let builtNames = Set(built.functionNames)
            lock.lock()
            compiled[unit] = built
            unitFunctions[unit] = builtNames
            for fn in builtNames {
                functionToUnit[fn] = unit
                missingFunctions.remove(fn)
            }
            inFlight.removeValue(forKey: unit)
            lock.unlock()
            flight.complete(.success((built, builtNames)))
            return (built, builtNames)
        } catch {
            lock.lock()
            inFlight.removeValue(forKey: unit)
            lock.unlock()
            flight.complete(.failure(error))
            throw error
        }
    }

    private static let tokRmsNorm: [UInt8] = Array("rms_norm".utf8)
    private static let tokRms: [UInt8] = Array("rms".utf8)
    private static let tokVjpRms: [UInt8] = Array("vjp_rms".utf8)
    private static let tokLayerNorm: [UInt8] = Array("layer_norm".utf8)
    private static let tokRope: [UInt8] = Array("rope".utf8)
    private static let tokSdpaVjp: [UInt8] = Array("sdpa_vjp".utf8)
    private static let tokSdpa: [UInt8] = Array("sdpa".utf8)
    private static let tokAttention: [UInt8] = Array("attention".utf8)
    private static let tokDotProduct: [UInt8] = Array("dot_product".utf8)
    private static let tokDotPrefix: [UInt8] = Array("dot_".utf8)
    private static let tokArgPrefix: [UInt8] = Array("arg_".utf8)
    private static let tokArgmax: [UInt8] = Array("argmax_".utf8)
    private static let tokArgmin: [UInt8] = Array("argmin_".utf8)
    private static let tokConv: [UInt8] = Array("conv".utf8)
    private static let tokIm2col: [UInt8] = Array("im2col".utf8)
    private static let tokWinograd: [UInt8] = Array("winograd".utf8)
    private static let tokFence: [UInt8] = Array("fence".utf8)
    private static let tokInputCoherent: [UInt8] = Array("input_coherent".utf8)
    private static let tokGatherMM: [UInt8] = Array("gather_mm".utf8)
    private static let tokGatedDelta: [UInt8] = Array("gated_delta".utf8)
    private static let tokVjp: [UInt8] = Array("vjp".utf8)
    private static let tokRbits: [UInt8] = Array("rbits".utf8)
    private static let tokSearchsorted: [UInt8] = Array("searchsorted".utf8)

    private static let dtypeMarkerBytes: [[UInt8]] = [
        "_bfloat16", "_float16", "_float32", "_float64", "_half",
        "_uint8", "_uint16", "_uint32", "_uint64",
        "_int8", "_int16", "_int32", "_int64",
        "_bool", "_complex64",
    ].map { Array($0.utf8) }

    @inline(__always)
    private static func utf8HasPrefix(_ haystack: [UInt8], _ prefix: [UInt8]) -> Bool {
        let n = prefix.count
        guard haystack.count >= n else { return false }
        for i in 0..<n where haystack[i] != prefix[i] { return false }
        return true
    }

    @inline(__always)
    private static func utf8Contains(_ haystack: [UInt8], _ needle: [UInt8]) -> Bool {
        let nLen = needle.count
        let hLen = haystack.count
        guard nLen > 0, hLen >= nLen else { return false }
        return haystack.withUnsafeBufferPointer { hBuf in
            needle.withUnsafeBufferPointer { nBuf in
                guard let hBase = hBuf.baseAddress, let nBase = nBuf.baseAddress else { return false }
                if nLen == 1 {
                    return Darwin.memchr(hBase, Int32(nBase[0]), hLen) != nil
                }
                let first = Int32(nBase[0])
                let last = nBase[nLen - 1]
                let limit = hLen - nLen + 1
                var pos = 0
                while pos < limit {
                    guard let found = Darwin.memchr(hBase.advanced(by: pos), first, limit - pos) else {
                        return false
                    }
                    let offset = UnsafeRawPointer(found) - UnsafeRawPointer(hBase)
                    if hBase[offset + nLen - 1] == last
                        && (nLen == 2 || Darwin.memcmp(hBase.advanced(by: offset + 1), nBase.advanced(by: 1), nLen - 2) == 0) {
                        return true
                    }
                    pos = offset + 1
                }
                return false
            }
        }
    }

    private func utf8Sources() -> [String: [UInt8]] {
        lock.lock()
        if let existing = sourceUTF8Cache {
            lock.unlock()
            return existing
        }
        var built: [String: [UInt8]] = [:]
        built.reserveCapacity(sources.count)
        for (unit, src) in sources {
            built[unit] = Array(src.utf8)
        }
        sourceUTF8Cache = built
        lock.unlock()
        return built
    }

    private static func symbolStemBytes(for nameBytes: [UInt8]) -> [[UInt8]] {
        var stems: [[UInt8]] = []
        let count = nameBytes.count
        guard count >= 4 else { return stems }
        nameBytes.withUnsafeBufferPointer { hBuf in
            guard let hBase = hBuf.baseAddress else { return }
            for marker in dtypeMarkerBytes {
                let mLen = marker.count
                guard count > mLen else { continue }
                let found: UnsafeMutableRawPointer? = marker.withUnsafeBufferPointer { mBuf in
                    guard let mBase = mBuf.baseAddress else { return nil }
                    return Darwin.memmem(hBase, count, mBase, mLen)
                }
                if let ptr = found {
                    let prefixLen = UnsafeRawPointer(ptr) - UnsafeRawPointer(hBase)
                    if prefixLen >= 4 {
                        let stem = Array(nameBytes[0..<prefixLen])
                        if !stems.contains(stem) { stems.append(stem) }
                    }
                }
            }
        }
        var partBounds: [(Int, Int)] = []
        var pos = 0
        while pos < count && partBounds.count < 3 {
            while pos < count && nameBytes[pos] == 0x5F { pos += 1 }
            let start = pos
            while pos < count && nameBytes[pos] != 0x5F { pos += 1 }
            if pos > start { partBounds.append((start, pos)) }
        }
        if partBounds.count >= 2 {
            let two = Array(nameBytes[partBounds[0].0..<partBounds[0].1]) + [0x5F] + Array(nameBytes[partBounds[1].0..<partBounds[1].1])
            if two.count >= 5 && !stems.contains(two) { stems.append(two) }
        }
        if partBounds.count >= 3 {
            let three = Array(nameBytes[partBounds[0].0..<partBounds[0].1]) + [0x5F]
                + Array(nameBytes[partBounds[1].0..<partBounds[1].1]) + [0x5F]
                + Array(nameBytes[partBounds[2].0..<partBounds[2].1])
            if three.count >= 6 && !stems.contains(three) { stems.append(three) }
        }
        return stems
    }

    func candidateUnits(for kernelName: String) -> [String] {
        // Tier 0: O(1) static symbol index emitted by build-qwen-asr.sh into mlx-default-shaders.json.
        if let indexed = staticSymbolIndex[kernelName] {
            var ordered: [String] = []
            ordered.reserveCapacity(sortedUnitKeys.count)
            ordered.append(indexed)
            for key in sortedUnitKeys where key != indexed {
                ordered.append(key)
            }
            return ordered
        }

        var ordered: [String] = []
        var seen: Set<String> = []
        ordered.reserveCapacity(sortedUnitKeys.count)
        func prefer(_ unit: String) {
            if sources[unit] != nil && seen.insert(unit).inserted {
                ordered.append(unit)
            }
        }

        let nameBytes = Array(kernelName.utf8)
        // Tier 1: Direct curated ASCII prefix/substring routes.
        if !nameBytes.isEmpty {
            if Self.utf8Contains(nameBytes, Self.tokRmsNorm)
                || Self.utf8HasPrefix(nameBytes, Self.tokRms)
                || Self.utf8HasPrefix(nameBytes, Self.tokVjpRms) {
                prefer("rms_norm.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokLayerNorm) {
                prefer("layer_norm.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokRope) {
                prefer("rope.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokSdpaVjp) {
                prefer("scaled_dot_product_attention_vjp.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokSdpa) {
                prefer("scaled_dot_product_attention.metal")
                prefer("steel/attn/kernels/steel_attention.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokAttention) {
                prefer("steel/attn/kernels/steel_attention.metal")
                prefer("scaled_dot_product_attention.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokDotProduct)
                || Self.utf8HasPrefix(nameBytes, Self.tokDotPrefix) {
                prefer("dot.metal")
            } else if Self.utf8HasPrefix(nameBytes, Self.tokArgPrefix)
                || Self.utf8HasPrefix(nameBytes, Self.tokArgmax)
                || Self.utf8HasPrefix(nameBytes, Self.tokArgmin) {
                prefer("arg_reduce.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokConv)
                || Self.utf8Contains(nameBytes, Self.tokIm2col)
                || Self.utf8Contains(nameBytes, Self.tokWinograd) {
                prefer("conv.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokFence)
                || Self.utf8Contains(nameBytes, Self.tokInputCoherent) {
                prefer("fence.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokGatherMM) {
                prefer("gather_mm_offsets.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokGatedDelta) {
                if Self.utf8Contains(nameBytes, Self.tokVjp) {
                    prefer("gated_delta_update_vjp.metal")
                } else {
                    prefer("gated_delta_update.metal")
                }
            } else if Self.utf8Contains(nameBytes, Self.tokRbits) {
                prefer("random.metal")
            } else if Self.utf8Contains(nameBytes, Self.tokSearchsorted) {
                prefer("searchsorted.metal")
            }
        }

        // Skip Tier-2/3 scans completely whenever Tier-1 matched a curated route.
        if ordered.isEmpty && !nameBytes.isEmpty {
            let byteSources = utf8Sources()
            let stems = Self.symbolStemBytes(for: nameBytes)
            // Shortest stem that is a prefix of `nameBytes` acts as a sound necessary-condition gate:
            // if a unit does not contain that prefix, it cannot contain `nameBytes` either.
            let gatePrefix: [UInt8]? = stems
                .filter { Self.utf8HasPrefix(nameBytes, $0) }
                .min { $0.count < $1.count }

            var stemMatched: [String] = []
            // Single pass over units: Tier-2 exact hits first, Tier-3 stem hits second.
            for key in sortedUnitKeys where !seen.contains(key) {
                guard let srcBytes = byteSources[key] else { continue }
                if let gate = gatePrefix, !Self.utf8Contains(srcBytes, gate) {
                    // Check only non-prefix stems (rare) when the prefix gate missed.
                    var otherHit = false
                    for stem in stems where !Self.utf8HasPrefix(stem, gate) {
                        if Self.utf8Contains(srcBytes, stem) {
                            otherHit = true
                            break
                        }
                    }
                    if otherHit { stemMatched.append(key) }
                    continue
                }
                if Self.utf8Contains(srcBytes, nameBytes) {
                    prefer(key)
                } else if gatePrefix != nil {
                    stemMatched.append(key)
                } else {
                    for stem in stems where Self.utf8Contains(srcBytes, stem) {
                        stemMatched.append(key)
                        break
                    }
                }
            }
            for key in stemMatched {
                prefer(key)
            }
        }

        // Tier 4: Full fallback so preprocessor macro expansion can never cause a false negative.
        for key in sortedUnitKeys where !seen.contains(key) {
            prefer(key)
        }
        return ordered
    }
}

enum MetalDefaultLibraryBootstrap {
    private struct StructuredShaderBundle: Decodable {
        let units: [String: String]
        let symbols: [String: String]?
    }

    private nonisolated(unsafe) static var sentinelPath: String = ""
    private nonisolated(unsafe) static var shaderUnits: [String: String] = [:]
    private nonisolated(unsafe) static var shaderSymbolIndex: [String: String]? = nil
    private nonisolated(unsafe) static var originalIMP: IMP?
    private nonisolated(unsafe) static var cachedLibrary: RuntimeCompositeMetalLibrary?
    private static let lock = NSLock()

    static func install() {
        let exeURL = URL(fileURLWithPath: CommandLine.arguments[0]).resolvingSymlinksInPath()
        let exeDir = exeURL.deletingLastPathComponent()

        let metallibCandidates = [
            exeDir.appendingPathComponent("mlx.metallib"),
            exeDir.appendingPathComponent("../Resources/mlx.metallib").standardizedFileURL,
        ]
        for candidate in metallibCandidates where FileManager.default.isReadableFile(atPath: candidate.path) {
            GPU.metallib = candidate
            return
        }

        var jsonCandidates: [URL] = []
        if let override = ProcessInfo.processInfo.environment["ZSJH_MLX_SHADERS_JSON"], !override.isEmpty {
            jsonCandidates.append(URL(fileURLWithPath: override))
        }
        jsonCandidates.append(exeDir.appendingPathComponent("mlx-default-shaders.json"))
        jsonCandidates.append(exeDir.appendingPathComponent("../Resources/mlx-default-shaders.json").standardizedFileURL)

        guard let shaderURL = jsonCandidates.first(where: { FileManager.default.isReadableFile(atPath: $0.path) }),
              let data = try? Data(contentsOf: shaderURL),
              let device = MTLCopyAllDevices().first ?? MTLCreateSystemDefaultDevice() else {
            return
        }

        let parsedUnits: [String: String]
        let parsedSymbols: [String: String]?
        if let flat = try? JSONDecoder().decode([String: String].self, from: data), !flat.isEmpty {
            parsedUnits = flat
            parsedSymbols = nil
        } else if let structured = try? JSONDecoder().decode(StructuredShaderBundle.self, from: data), !structured.units.isEmpty {
            parsedUnits = structured.units
            parsedSymbols = structured.symbols
        } else {
            return
        }

        lock.lock()
        guard originalIMP == nil else {
            let existing = cachedLibrary
            lock.unlock()
            existing?.prewarmCoreUnitsInBackground()
            return
        }

        shaderUnits = parsedUnits
        shaderSymbolIndex = parsedSymbols
        // `device.cpp` checks `get_metallib_path()` and passes it directly to `newLibraryWithFile:error:`.
        let virtualPath = shaderURL.deletingLastPathComponent().appendingPathComponent("__zsjh_runtime_mlx__.metallib").path
        sentinelPath = virtualPath
        GPU.metallib = URL(fileURLWithPath: virtualPath)

        let selector = NSSelectorFromString("newLibraryWithFile:error:")
        guard let deviceClass: AnyClass = object_getClass(device),
              let method = class_getInstanceMethod(deviceClass, selector) else {
            lock.unlock()
            return
        }

        let eagerComposite = RuntimeCompositeMetalLibrary(device: device, sources: parsedUnits, staticSymbolIndex: parsedSymbols)
        cachedLibrary = eagerComposite

        typealias OrigFn = @convention(c) (AnyObject, Selector, NSString, UnsafeMutablePointer<NSError?>?) -> UnsafeMutableRawPointer?
        let previousIMP = method_getImplementation(method)
        originalIMP = previousIMP

        let replacementBlock: @convention(block) (AnyObject, NSString, UnsafeMutablePointer<NSError?>?) -> UnsafeMutableRawPointer? = { recv, path, errPtr in
            if (path as String) == MetalDefaultLibraryBootstrap.sentinelPath {
                MetalDefaultLibraryBootstrap.lock.lock()
                defer { MetalDefaultLibraryBootstrap.lock.unlock() }
                if let mtlDev = recv as? (any MTLDevice) {
                    if let existing = MetalDefaultLibraryBootstrap.cachedLibrary,
                       existing.device.registryID == mtlDev.registryID {
                        return Unmanaged.passRetained(existing).toOpaque()
                    }
                    let composite = RuntimeCompositeMetalLibrary(
                        device: mtlDev,
                        sources: MetalDefaultLibraryBootstrap.shaderUnits,
                        staticSymbolIndex: MetalDefaultLibraryBootstrap.shaderSymbolIndex
                    )
                    MetalDefaultLibraryBootstrap.cachedLibrary = composite
                    return Unmanaged.passRetained(composite).toOpaque()
                }
            }
            guard let orig = MetalDefaultLibraryBootstrap.originalIMP else { return nil }
            let fn = unsafeBitCast(orig, to: OrigFn.self)
            return fn(recv, selector, path, errPtr)
        }
        let newIMP = imp_implementationWithBlock(replacementBlock)
        method_setImplementation(method, newIMP)
        lock.unlock()

        // Start compiling core Qwen3-ASR Metal shader units concurrently while weights load from disk.
        prewarmCoreUnitsInBackground()
    }

    static func prewarmCoreUnitsInBackground() {
        lock.lock()
        let library = cachedLibrary
        lock.unlock()
        library?.prewarmCoreUnitsInBackground()
    }
}
