/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#ifndef AR_CAPTURE_IMAGE_UTILS_H
#define AR_CAPTURE_IMAGE_UTILS_H

#include "capture_types.h"

#include <ar/ar_engine_core.h>

#include <cstdint>
#include <string>
#include <vector>

namespace ARCapture {

// ---------------------------------------------------------------------------
// Raw image copy (runs on the AR thread; must be a plain memory copy).
// ---------------------------------------------------------------------------

// Copies the planes of an AcquireCameraImage() result into `out` and releases
// nothing (the caller releases the ARImage). Reads the three YUV_420_888 planes
// by index and stride. An ambiguous or unsupported layout fails closed.
bool CopyARImage(const AREngine_ARSession *session, const AREngine_ARImage *image, RawImage &out,
                 std::string &error);

// ---------------------------------------------------------------------------
// Decode and quality measurement (quality on AR thread, decode on writer thread).
// ---------------------------------------------------------------------------

// Decodes a copied raw image into tightly packed RGB888.
bool DecodeRawImage(const RawImage &image, RgbImage &out, std::string &error);

// Measures the centre ROI of the luma channel: mean luma (0..255) and
// Laplacian variance (8-bit units). `roiFraction` selects the centred square
// fraction of the frame (e.g. 0.5 = the central half of width and height).
// Works for YUV images (uses the Y plane) and for packed RGB images (converts
// to luma on the fly). Returns false when the image cannot be sampled.
bool MeasureImageQuality(const RawImage &image, float roiFraction, FrameQuality &quality);

// ---------------------------------------------------------------------------
// Depth / confidence (unchanged behaviour from v1.1).
// ---------------------------------------------------------------------------

// Resolves the 16-bit depth plane layout from the SDK-reported strides. Some
// SDK builds report pixelStride in samples (1 sample = 16 bits) instead of
// bytes, so pixelStride == 1 with a byte or sample row stride is accepted when
// the buffer length proves the layout. Exposed for host tests.
bool ResolveDepthLayout(int32_t width, int32_t height, int32_t rowStride, int32_t pixelStride,
                        int32_t length, int32_t &rowBytes, bool &padded);

// Copies a 16-bit depth image into a tightly packed width*height vector.
// `rejectReason` (optional) receives the DepthReject code on failure.
bool ReadDepthImage(const AREngine_ARSession *session, const AREngine_ARImage *image,
                    std::vector<uint16_t> &depth, int32_t &width, int32_t &height, int64_t &timestampNs,
                    std::string &error, int32_t *rejectReason = nullptr);

// Copies an 8-bit confidence image and maps the AR Engine enum 0/1/2 to 0/128/255.
bool ReadConfidenceImage(const AREngine_ARSession *session, const AREngine_ARImage *image,
                         std::vector<uint8_t> &confidence, int32_t &width, int32_t &height, std::string &error);

} // namespace ARCapture

#endif // AR_CAPTURE_IMAGE_UTILS_H
