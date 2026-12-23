// Host only: shim the unavailable device API. Camera acquisition must never
// be called here. Decoding, metric computation and encoding use production code.
#pragma once

#include <cstdlib>
struct AREngine_ARSession;
struct AREngine_ARImage;
enum AREngine_ARImageFormat { ARENGINE_IMAGE_UNKNOWN, ARENGINE_IMAGE_YUV_420_888 };
constexpr int ARENGINE_SUCCESS = 0;

inline int HMS_AREngine_ARImage_GetFormat(...) { std::abort(); }
inline int HMS_AREngine_ARImage_GetPlaneData(...) { std::abort(); }
inline int HMS_AREngine_ARImage_GetPlaneRowStride(...) { std::abort(); }
inline int HMS_AREngine_ARImage_GetPlanePixelStride(...) { std::abort(); }
inline int HMS_AREngine_ARImage_GetPlaneCount(...) { std::abort(); }
inline int HMS_AREngine_ARImage_GetWidth(...) { std::abort(); }
inline int HMS_AREngine_ARImage_GetHeight(...) { std::abort(); }
inline int HMS_AREngine_ARImage_GetTimestamp(...) { std::abort(); }
