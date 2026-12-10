import Foundation
import MLX
import Metal
import ObjectiveC.runtime

/// Runtime Metal default-library provider for CommandLineTools builds without `xcrun metal`.
/// When a precompiled `mlx.metallib` exists beside the executable, MLX loads it directly.
/// Otherwise, each MLX default `.metal` translation unit is compiled on demand via `Metal.framework`.
final class RuntimeCompositeMetalLibrary: NSObject {
    private let metalDevice: any MTLDevice
    private let sources: [String: String]
    private let lock = NSLock()
    private var compiled: [String: any MTLLibrary] = [:]
    @objc var label: String? = "com.zsjh.qwenasr.mlx-default"

    init(device: any MTLDevice, sources: [String: String]) {
        self.metalDevice = device
        self.sources = sources
        super.init()
    }

    @objc var device: any MTLDevice { metalDevice }

    @objc var functionNames: [String] {
        lock.lock()
        let libs = Array(compiled.values)
        lock.unlock()
        return libs.flatMap(\.functionNames)
    }

    @objc(newFunctionWithName:)
    func newFunction(withName name: String) -> (any MTLFunction)? {
        for unit in candidateUnits(for: name) {
            guard let lib = try? library(forUnit: unit) else { continue }
            if let fn = lib.makeFunction(name: name) {
                return fn
            }
        }
        return nil
    }

    @objc(newFunctionWithDescriptor:error:)
    func newFunction(withDescriptor descriptor: MTLFunctionDescriptor) throws -> any MTLFunction {
        let targetName = descriptor.name ?? ""
        var lastError: Error?
        for unit in candidateUnits(for: targetName) {
            do {
                let lib = try library(forUnit: unit)
                if lib.functionNames.contains(targetName) {
                    return try lib.makeFunction(descriptor: descriptor)
                }
            } catch {
                lastError = error
            }
        }
        throw lastError ?? NSError(
            domain: "ZSJHQwenASR.Metal",
            code: 404,
            userInfo: [NSLocalizedDescriptionKey: "Metal kernel not found: \(targetName)"]
        )
    }

    @objc(newFunctionWithName:constantValues:error:)
    func newFunction(withName name: String, constantValues: MTLFunctionConstantValues) throws -> any MTLFunction {
        var lastError: Error?
        for unit in candidateUnits(for: name) {
            do {
                let lib = try library(forUnit: unit)
                if lib.functionNames.contains(name) {
                    return try lib.makeFunction(name: name, constantValues: constantValues)
                }
            } catch {
                lastError = error
            }
        }
        throw lastError ?? NSError(
            domain: "ZSJHQwenASR.Metal",
            code: 404,
            userInfo: [NSLocalizedDescriptionKey: "Metal specialized kernel not found: \(name)"]
        )
    }

    private func library(forUnit unit: String) throws -> any MTLLibrary {
        lock.lock()
        if let cached = compiled[unit] {
            lock.unlock()
            return cached
        }
        let source = sources[unit]
        lock.unlock()

        guard let source else {
            throw NSError(
                domain: "ZSJHQwenASR.Metal",
                code: 2,
                userInfo: [NSLocalizedDescriptionKey: "Missing shader unit: \(unit)"]
            )
        }
        let options = MTLCompileOptions()
        // Match upstream CMakeLists.txt `-fno-fast-math` for default.metallib numerical stability.
        options.mathMode = .safe
        if #available(macOS 26.0, *) {
            options.languageVersion = .version4_0
        } else {
            options.languageVersion = .version3_2
        }
        let built = try metalDevice.makeLibrary(source: source, options: options)
        lock.lock()
        if let existing = compiled[unit] {
            lock.unlock()
            return existing
        }
        compiled[unit] = built
        lock.unlock()
        return built
    }

    private func candidateUnits(for kernelName: String) -> [String] {
        var ordered: [String] = []
        func prefer(_ unit: String) {
            if sources[unit] != nil && !ordered.contains(unit) {
                ordered.append(unit)
            }
        }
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
        for key in sources.keys.sorted() where !ordered.contains(key) {
            ordered.append(key)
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
        defer { lock.unlock() }
        guard originalIMP == nil else { return }

        shaderUnits = parsed
        // `device.cpp` checks `get_metallib_path()` and passes it directly to `newLibraryWithFile:error:`.
        let virtualPath = shaderURL.deletingLastPathComponent().appendingPathComponent("__zsjh_runtime_mlx__.metallib").path
        sentinelPath = virtualPath
        GPU.metallib = URL(fileURLWithPath: virtualPath)

        let selector = NSSelectorFromString("newLibraryWithFile:error:")
        guard let deviceClass: AnyClass = object_getClass(device),
              let method = class_getInstanceMethod(deviceClass, selector) else {
            return
        }

        typealias OrigFn = @convention(c) (AnyObject, Selector, NSString, UnsafeMutablePointer<NSError?>?) -> UnsafeMutableRawPointer?
        let previousIMP = method_getImplementation(method)
        originalIMP = previousIMP

        let replacementBlock: @convention(block) (AnyObject, NSString, UnsafeMutablePointer<NSError?>?) -> UnsafeMutableRawPointer? = { recv, path, errPtr in
            if (path as String) == MetalDefaultLibraryBootstrap.sentinelPath {
                MetalDefaultLibraryBootstrap.lock.lock()
                defer { MetalDefaultLibraryBootstrap.lock.unlock() }
                if let existing = MetalDefaultLibraryBootstrap.cachedLibrary {
                    return Unmanaged.passRetained(existing).toOpaque()
                }
                if let mtlDev = recv as? (any MTLDevice) {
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
    }
}
