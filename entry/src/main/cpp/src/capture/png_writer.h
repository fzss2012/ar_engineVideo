/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#ifndef AR_CAPTURE_PNG_WRITER_H
#define AR_CAPTURE_PNG_WRITER_H

#include <cstdint>
#include <string>

namespace ARCapture {

// Writes a single-channel 8-bit PNG. rowStrideBytes must be >= width.
bool WritePngGray8(const std::string &path, const uint8_t *data, int32_t width, int32_t height,
                   int32_t rowStrideBytes);

// Writes a single-channel 16-bit PNG (big-endian samples in the PNG stream).
// Values are kept as-is; depth is expected to be millimeters.
bool WritePngGray16(const std::string &path, const uint16_t *data, int32_t width, int32_t height,
                    int32_t rowStrideBytes);

} // namespace ARCapture

#endif // AR_CAPTURE_PNG_WRITER_H
