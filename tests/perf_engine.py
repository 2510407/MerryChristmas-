"""Run with python3 tests/perf_engine.py CLEAN_ENGINE PATCHED_ENGINE.

Use the pinned engine and a copy after the Pages performance patch step.
Compiles the actual dispatch and upload code with a recording queue on the host.
No browser, Emscripten SDK or game data required. Requires g++ with C++20.
"""
from pathlib import Path
from subprocess import run
from tempfile import TemporaryDirectory
import sys


def section(path, start, stop):
    text = path.read_text()
    first = text.index(start)
    return text[first:text.index(stop, first)]


def dispatch(root, namespace):
    base = root / "src/dynarmic/src/dynarmic/backend/interp"
    header = section(base / "wasm_jit.h", "struct DispatchEntry {", "/// Builds a module")
    source = base / "wasm_jit.cpp"
    body = section(source, "u64 DispatchTables::NextId()", "void DispatchTables::Clear()")
    clear = section(source, "void DispatchTables::Clear()", "\n}\n")
    return "namespace " + namespace + " {\n" + header + body + clear + "\n}\n}\n"


def scheduler(root):
    base = root / "src/video_core/renderer_webgpu"
    source = base / "wgpu_scheduler.cpp"
    flush = section(source, "void Scheduler::Flush()", "\n}\n")
    assert flush.index("DrainRingWrites();") < flush.index("queue.Submit(")
    ring = (base / "wgpu_uniform_ring.cpp").read_text()
    assert ring.index("scheduler.Flush();") < ring.index("scheduler.StageRingWrite(")
    fields = section(base / "wgpu_scheduler.h", "    void DrainRingWrites();",
                     "    void BeginPass(")
    methods = section(source, "void Scheduler::DrainRingWrites()", "void Scheduler::Flush()")
    code = QUEUE + fields + "};\n" + methods
    if "UniformRing::Reserve" in ring:
        code += UNIFORMS + section(base / "wgpu_uniform_ring.cpp", "u32 UniformRing::Reserve",
                                   "} // namespace WebGPU")
        code += section(base / "wgpu_pipeline_cache.cpp", "void CopyUniform(", "u32 UniformBindingSize(")
        code += UNIFORM_TEST
    else:
        code += "void test_uniforms() {}"
    return code


HEADERS = """
#include <algorithm>
#include <array>
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstring>
#include <iostream>
#include <functional>
#include <memory>
#include <mutex>
#include <random>
#include <span>
#include <thread>
#include <unordered_map>
#include <vector>
using u64 = uint64_t;
using u32 = uint32_t;
using u8 = uint8_t;
"""

QUEUE = """
namespace wgpu {
struct Buffer {
    int id{};
    explicit operator bool() const { return id != 0; }
    int Get() const { return id; }
};
}
struct Thread {
    static Thread& Get() { static Thread instance; return instance; }
    struct Queue {
        size_t calls = 0;
        u8 memory[2][262144]{};
        void WriteBuffer(wgpu::Buffer buffer, u64 offset, const u8* data, size_t size) {
            assert(size % 4 == 0 && offset + size <= sizeof(memory[0]));
            std::memcpy(memory[buffer.id] + offset, data, size);
            ++calls;
        }
    } queue;
};
struct Scheduler {
    std::vector<std::function<void()>> commands;
    Scheduler& Encoder() { return *this; }
    void CopyBufferToBuffer(wgpu::Buffer src, u64 off, wgpu::Buffer dst, u64 target, u64 len) {
        assert(!(off % 4 || target % 4 || len % 4));
        commands.push_back([=] {
            auto& mem = Thread::Get().queue.memory;
            std::memcpy(mem[dst.id] + target, mem[src.id] + off, len);
        });
    }
    void ClearBuffer(wgpu::Buffer dst, u64 target, u64 len) {
        commands.push_back([=] {
            std::memset(Thread::Get().queue.memory[dst.id] + target, 0, len);
        });
    }
    void Flush() {
        DrainRingWrites();
        for (auto& command : commands) command();
        commands.clear();
    }
    void StageRingWrite(const wgpu::Buffer&, u64, std::span<const u8>);
"""

UNIFORMS = """
namespace Common {
u64 AlignUp(u64 n, u64 alignment) { return (n + alignment - 1) & ~(alignment - 1); }
}
struct UniformRing {
    Scheduler& scheduler;
    wgpu::Buffer buffer{0};
    u64 cursor = 0, size = 1024;
    static constexpr u32 ALIGNMENT = 256;
    const wgpu::Buffer& Buffer() const { return buffer; }
    u32 Reserve(u64);
    u32 Push(std::span<const u8>);
};
struct BufferDescriptor {
    wgpu::Buffer buffer;
    u64 offset, size;
    std::vector<u8> data;
};
"""

UNIFORM_TEST = """
void test_uniforms() {
    Scheduler scheduler;
    UniformRing ring{scheduler};
    auto& mem = Thread::Get().queue.memory;
    std::memset(mem[0], 0xcc, 1024);
    std::memset(mem[1] + 4, 0x42, 32);
    BufferDescriptor cpu{{0}, 0, 12, std::vector<u8>(12, 0x31)};
    BufferDescriptor gpu{{1}, 4, 16, {}};
    assert(SnapshotUniform(scheduler, ring, cpu, 16) == 0);
    assert(SnapshotUniform(scheduler, ring, gpu, 32) == 256);
    const auto pack = ring.Push(std::vector<u8>(64, 0x25));
    assert(pack == 512);
    CopyUniform(scheduler, ring, gpu, pack + 16, 16);
    assert(SnapshotUniform(scheduler, ring, gpu, 8) == 768);
    assert(ring.Reserve(32) == 0); // Wrap submits previous commands.
    for (int i = 0; i < 16; ++i) {
        assert(mem[0][i] == (i < 12 ? 0x31 : 0));
        assert(mem[0][256 + i] == 0x42 && mem[0][272 + i] == 0);
    }
    for (int i = 0; i < 64; ++i)
        assert(mem[0][pack + i] == (i >= 16 && i < 32 ? 0x42 : 0x25));
    assert(mem[0][775] == 0x42 && mem[0][776] == 0xcc);
    std::cout << "CPU, GPU and packed uniforms passed" << std::endl;
}
"""

TESTS = """
int main() {
    baseline::DispatchTables original;
    patched::DispatchTables current, other;
    auto& x = original.ForThisThread();
    auto& y = current.ForThisThread();
    assert(&other.ForThisThread() != &y && &current.ForThisThread() == &y);
    std::thread worker([&] { assert(&current.ForThisThread() != &y); });
    worker.join();
    for (u32 i = 0; i < 500000; ++i) {
        const u64 pc = i % 9 == 0 ? 4 + 8192ULL * (i % 103) : 4;
        const bool a = original.Insert(x, {pc, i / 500, 1});
        const bool b = current.Insert(y, {pc, i / 500, 1});
        assert(a == b && x.mask == y.mask);
        assert(x.displaced == y.displaced && x.inserts == y.inserts);
    }
    assert(y.mask + 1 > current.kMinEntries);
    assert(!std::memcmp(x.entries.get(), y.entries.get(), sizeof(*y.entries.get()) * (y.mask + 1)));
    current.Clear();
    assert(!y.inserts && !y.displaced && !y.entries[1].location);
    std::cout << "Dispatch parity and invalidation passed" << std::endl;

    Scheduler scheduler;
    auto& queue = Thread::Get().queue;
    for (int i = 0; i < 1024; ++i)
        scheduler.StageRingWrite({0}, i * 256, std::vector<u8>(64, i));
    scheduler.DrainRingWrites();
    assert(queue.calls == 4);
    for (int i = 0; i < 1024; ++i)
        for (int j = 0; j < 64; ++j)
            assert(queue.memory[0][i * 256 + j] == u8(i));

    // Verify only live spans. Alignment gaps are deliberately unspecified.
    struct Write { int ring; u64 offset; std::vector<u8> data; };
    std::vector<Write> live;
    auto submit = [&] {
        scheduler.DrainRingWrites();
        for (auto& w : live)
            assert(!std::memcmp(queue.memory[w.ring] + w.offset, w.data.data(), w.data.size()));
        live.clear();
    };
    std::mt19937 rng(42);
    u64 cursor[2]{};
    for (int i = 0; i < 20000; ++i) {
        const int ring = rng() % 2;
        const size_t size = rng() % 40 == 0 ? 65540 : 4 * (rng() % 1024 + 1);
        if (cursor[ring] + size > sizeof(queue.memory[0])) {
            submit();
            cursor[ring] = 0;
        }
        std::vector<u8> data(size, i);
        live.push_back({ring, cursor[ring], data});
        scheduler.StageRingWrite({ring}, cursor[ring], data);
        cursor[ring] += (size + 255) & ~size_t(255);
        if (rng() % 50 == 0) submit();
    }
    submit();
    test_uniforms();
    std::cout << "Batching, buffer switches, wrap and large uploads passed" << std::endl;
}
"""

if __name__ == "__main__":
    clean, patched = map(Path, sys.argv[1:])
    code = (HEADERS + dispatch(clean, "baseline") + dispatch(patched, "patched")
            + scheduler(patched) + TESTS)
    with TemporaryDirectory() as temp:
        binary = Path(temp) / "perf_engine"
        run(["g++", "-x", "c++", "-std=c++20", "-O2", "-pthread", "-fsanitize=undefined",
             "-fno-sanitize-recover=undefined", "-", "-o", binary], input=code, text=True, check=True)
        run([binary], check=True)
