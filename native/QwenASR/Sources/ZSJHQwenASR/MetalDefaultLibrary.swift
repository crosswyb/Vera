import Foundation
import MLX
import Metal
import ObjectiveC.runtime

/// Runtime Metal default-library provider for CommandLineTools builds without `xcrun metal`.
/// When a precompiled `mlx.metallib` exists beside the executable, MLX loads it directly.
/// Otherwise, each MLX default `.metal` translation unit is compiled via `Metal.framework`
/// with per-unit in-flight deduplication and optional background prewarming of core Qwen units.
final class RuntimeCompositeMetalLibrary: NSObject, @unchecked Sendable {
    /// Core Metal shader units exercised during Qwen3-ASR audio encoding & text decoding,
    /// ordered heaviest-first so background parallel compilation hides behind weight loading.
    static let qwenCoreUnits: [String] = [
        "steel/attn/kernels/steel_attention.metal",
        "scaled_dot_product_attention.metal",
        "conv.metal",
        "rms_norm.metal",
        "layer_norm.metal",
        "rope.metal",
        "arg_reduce.metal",
        "fence.metal",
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
    private let lock = NSLock()
    private var compiled: [String: any MTLLibrary] = [:]
    private var inFlight: [String: UnitCompileFlight] = [:]
    private var compileAttempts: [String: Int] = [:]
    private var functionToUnit: [String: String] = [:]
    private var unitFunctions: [String: Set<String>] = [:]
    private var missingFunctions: Set<String> = []
    private var prewarmStarted = false
    private let prewarmGroup = DispatchGroup()
    @objc var label: String? = "com.zsjh.qwenasr.mlx-default"

    init(device: any MTLDevice, sources: [String: String]) {
        self.metalDevice = device
        self.sources = sources
        self.sortedUnitKeys = sources.keys.sorted()
        super.init()
    }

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

    private static func symbolStems(for kernelName: String) -> [String] {
        let dtypeMarkers = [
            "_bfloat16", "_float16", "_float32", "_float64", "_half",
            "_uint8", "_uint16", "_uint32", "_uint64",
            "_int8", "_int16", "_int32", "_int64",
            "_bool", "_complex64",
        ]
        var stems: [String] = []
        for marker in dtypeMarkers {
            if let range = kernelName.range(of: marker) {
                let prefix = String(kernelName[..<range.lowerBound])
                if prefix.count >= 4 && !stems.contains(prefix) {
                    stems.append(prefix)
                }
            }
        }
        let parts = kernelName.split(separator: "_", omittingEmptySubsequences: true)
        if parts.count >= 2 {
            let two = "\(parts[0])_\(parts[1])"
            if two.count >= 5 && !stems.contains(two) {
                stems.append(two)
            }
        }
        if parts.count >= 3 {
            let three = "\(parts[0])_\(parts[1])_\(parts[2])"
            if three.count >= 6 && !stems.contains(three) {
                stems.append(three)
            }
        }
        return stems
    }

    func candidateUnits(for kernelName: String) -> [String] {
        var ordered: [String] = []
        var seen: Set<String> = []
        ordered.reserveCapacity(sortedUnitKeys.count)
        func prefer(_ unit: String) {
            if sources[unit] != nil && seen.insert(unit).inserted {
                ordered.append(unit)
            }
        }
        // Tier 1: Direct curated prefix/substring routes.
        if kernelName.contains("rms_norm") {
            prefer("rms_norm.metal")
        } else if kernelName.contains("layer_norm") {
            prefer("layer_norm.metal")
        } else if kernelName.contains("rope") {
            prefer("rope.metal")
        } else if kernelName.contains("sdpa_vjp") {
            prefer("scaled_dot_product_attention_vjp.metal")
        } else if kernelName.contains("sdpa") {
            prefer("scaled_dot_product_attention.metal")
            prefer("steel/attn/kernels/steel_attention.metal")
        } else if kernelName.contains("attention") {
            prefer("steel/attn/kernels/steel_attention.metal")
            prefer("scaled_dot_product_attention.metal")
        } else if kernelName.contains("dot_product") || kernelName.hasPrefix("dot_") {
            prefer("dot.metal")
        } else if kernelName.hasPrefix("arg_") {
            prefer("arg_reduce.metal")
        } else if kernelName.contains("conv") || kernelName.contains("im2col") || kernelName.contains("winograd") {
            prefer("conv.metal")
        } else if kernelName.contains("fence") || kernelName.contains("input_coherent") {
            prefer("fence.metal")
        } else if kernelName.contains("gather_mm") {
            prefer("gather_mm_offsets.metal")
        } else if kernelName.contains("gated_delta_update_vjp") {
            prefer("gated_delta_update_vjp.metal")
        } else if kernelName.contains("gated_delta_update") {
            prefer("gated_delta_update.metal")
        } else if kernelName.contains("rbits") {
            prefer("random.metal")
        } else if kernelName.contains("searchsorted") {
            prefer("searchsorted.metal")
        }

        // Tier 2: Lightweight text pre-screening for exact kernel name.
        if !kernelName.isEmpty {
            for key in sortedUnitKeys where !seen.contains(key) {
                if let src = sources[key], src.contains(kernelName) {
                    prefer(key)
                }
            }
            // Tier 3: Stem pre-screening for macro-instantiated kernel families (e.g. `"foo_" #dtype`).
            let stems = Self.symbolStems(for: kernelName)
            if !stems.isEmpty {
                for key in sortedUnitKeys where !seen.contains(key) {
                    guard let src = sources[key] else { continue }
                    for stem in stems where src.contains(stem) {
                        prefer(key)
                        break
                    }
                }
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
    private nonisolated(unsafe) static var sentinelPath: String = ""
    private nonisolated(unsafe) static var shaderUnits: [String: String] = [:]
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
              let parsed = try? JSONDecoder().decode([String: String].self, from: data),
              !parsed.isEmpty,
              let device = MTLCopyAllDevices().first ?? MTLCreateSystemDefaultDevice() else {
            return
        }

        lock.lock()
        guard originalIMP == nil else {
            let existing = cachedLibrary
            lock.unlock()
            existing?.prewarmCoreUnitsInBackground()
            return
        }

        shaderUnits = parsed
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

        let eagerComposite = RuntimeCompositeMetalLibrary(device: device, sources: parsed)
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
                    let composite = RuntimeCompositeMetalLibrary(device: mtlDev, sources: MetalDefaultLibraryBootstrap.shaderUnits)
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
