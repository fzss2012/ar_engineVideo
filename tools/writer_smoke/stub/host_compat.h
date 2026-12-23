// Host-only portability shims for compiling the production writer with the
// Windows LLVM/clang toolchain (MSVC UCRT).
//
// capture_writer.cpp uses the POSIX gmtime_r/localtime_r functions that OHOS
// provides but MSVC does not. Defining them here as inline wrappers around the
// MSVC *_s variants keeps capture_writer.cpp itself unmodified.
// Not part of the HarmonyOS build.
#ifndef WRITER_SMOKE_HOST_COMPAT_H_
#define WRITER_SMOKE_HOST_COMPAT_H_

#include <ctime>

#if defined(_WIN32)
inline std::tm *gmtime_r(const std::time_t *time, std::tm *result)
{
    return ::gmtime_s(result, time) == 0 ? result : nullptr;
}

inline std::tm *localtime_r(const std::time_t *time, std::tm *result)
{
    return ::localtime_s(result, time) == 0 ? result : nullptr;
}
#endif

#endif // WRITER_SMOKE_HOST_COMPAT_H_
