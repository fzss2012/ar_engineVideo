// Host-only replacement for entry/src/main/cpp/src/utils/log.h.
//
// The production file wraps OH_LOG_Print (hilog) and the writer uses OHOS
// "%{public}s" format annotations, which plain printf does not understand.
// This stub strips the "{public}"-style annotation and prints via printf so a
// host run shows the writer's warnings verbatim.
// Not part of the HarmonyOS build.
#ifndef WRITER_SMOKE_STUB_UTILS_LOG_H_
#define WRITER_SMOKE_STUB_UTILS_LOG_H_

#include <cstdarg>
#include <cstdio>

namespace writer_smoke_log {

inline void Write(const char *format, ...)
{
    char sanitized[1024];
    size_t out = 0;
    for (size_t index = 0; format[index] != '\0' && out + 1 < sizeof(sanitized); ++index) {
        if (format[index] == '%' && format[index + 1] == '{') {
            size_t end = index + 2;
            while (format[end] != '\0' && format[end] != '}') {
                ++end;
            }
            if (format[end] == '}') {
                sanitized[out++] = '%';
                index = end;
                continue;
            }
        }
        sanitized[out++] = format[index];
    }
    sanitized[out] = '\0';
    va_list args;
    va_start(args, format);
    std::vprintf(sanitized, args);
    va_end(args);
    std::printf("\n");
    std::fflush(stdout);
}

} // namespace writer_smoke_log

#ifndef LOGI
#define LOGI(...) ::writer_smoke_log::Write(__VA_ARGS__)
#endif
#ifndef LOGD
#define LOGD(...) ::writer_smoke_log::Write(__VA_ARGS__)
#endif
#ifndef LOGW
#define LOGW(...) ::writer_smoke_log::Write(__VA_ARGS__)
#endif
#ifndef LOGE
#define LOGE(...) ::writer_smoke_log::Write(__VA_ARGS__)
#endif

#endif // WRITER_SMOKE_STUB_UTILS_LOG_H_
