// Build twice. The control archive supplies libc++ inline definitions. The
// consumer must resolve them from the archive under test (checked in its map).
#include <string>

#ifdef CONTROL
std::string copy_string(const std::string& s) { return s; }
void assign_string(std::string& s, const char* p, size_t n, const std::string& t) {
    s.assign(p, n);
    s.assign(p);
    s = t;
}
#else
#include <cstdlib>
#include <exception>
#include <new>

static bool armed;
void* operator new(std::size_t n) {
    if (armed) {
        armed = false; // allow the exception machinery to allocate
        throw 42;
    }
    if (void* p = std::malloc(n ? n : 1)) return p;
    throw std::bad_alloc();
}

// Call libc++'s out-of-line copy helper directly to avoid emitting a competing
// copy in the consumer. The long input forces an allocation within that frame.
extern "C" void init(std::string*, const char*, std::size_t)
    asm("__ZNSt3__112basic_stringIcNS_11char_traitsIcEENS_9allocatorIcEEE25__init_copy_ctor_externalEPKcm");

int main() {
    std::set_terminate([] { std::_Exit(86); });
    std::string dest;
    const char source[1024] = {};
    armed = true;
    try {
        init(&dest, source, sizeof(source) - 1);
    } catch (int value) {
        return value == 42 ? 0 : 2;
    }
    return 3;
}
#endif
