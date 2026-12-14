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
    return QUEUE + fields + "};\n" + methods


HEADERS = """
#include <algorithm>
#include <array>
#include <atomic>
#include <cassert>
#include <cstdint>
#include <cstring>
#include <iostream>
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
    void StageRingWrite(const wgpu::Buffer&, u64, std::span<const u8>);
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
